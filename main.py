"""Bitunix Futures trading agent — orchestration.

  python main.py scan          live discovery + ranked low-minimum report, then exit
  python main.py run           full hybrid loop (REST polling + WebSocket monitor)
  python main.py paper         deterministic fake-exchange loop (no keys, no orders)
  python main.py backtest      replay fetched candles through the real gates
  python main.py selftest      offline checks of signing/rounding/enum invariants

Architecture:
  REST  = source of truth (discovery, sizing, order submission, reconnect reconciliation)
  WS    = fast mirror   (balance / position / order / tpsl push -> local state + telemetry)
The poll loop only submits when REST says we are flat; WS never authorises an entry.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
import time
from dataclasses import dataclass, field
from typing import Optional

from bitunix_rest import BitunixError, BitunixRest, to_float
from config import (
    Config, WS_KLINE_SUFFIX,
)
from executor import Executor
from strategy import Decision, Strategy, best_bid_ask, explain
from symbol_scanner import SymbolScanner, print_startup_report
from telemetry import Telemetry, classify_exit

log = logging.getLogger("bitunix.main")


@dataclass
class AgentState:
    """Local mirror of exchange state. REST wins on every reconciliation."""
    available: float = 0.0
    position: Optional[dict] = None          # pending_positions row / WS position payload
    working_orders: dict = field(default_factory=dict)
    armed_symbol: str = ""
    last_decision: Optional[Decision] = None
    cycle: int = 0
    entries: int = 0
    blocked: int = 0
    ws_events: dict = field(default_factory=dict)
    _pending_exit: Optional[str] = None

    @property
    def flat(self) -> bool:
        return self.position is None or to_float(self.position.get("qty")) <= 0


class Agent:
    def __init__(self, cfg: Config, rest: BitunixRest, scanner: SymbolScanner,
                 strategy: Strategy, executor: Executor, tele: Telemetry):
        self.cfg, self.rest, self.scanner = cfg, rest, scanner
        self.strategy, self.executor, self.tele = strategy, executor, tele
        self.state = AgentState()
        self.ws_priv: Optional[BitunixWS] = None
        self.ws_pub: Optional[BitunixWS] = None
        self._stop = asyncio.Event()
        self._book: dict[str, dict] = {}      # live WS depth overlay per symbol
        self.simulated_balance: Optional[float] = None  # set only by --balance on `run`
        self.cycle_count = 0            # symbols assessed in the current poll cycle
        self._warned_ws: set[str] = set()
        self._max_cycles = 0

    # ------------------------------------------------------------ WS wiring
    async def _on_push(self, data: dict) -> None:
        ch = data.get("ch", "")
        payload = data.get("data")
        if ch in ("balance", "position", "order", "tpsl"):
            await self._on_private(ch, payload, data)
            return
        if ch.startswith(("market_kline_", "mark_kline_", "depth_", "ticker", "price", "trade")):
            self._on_public(ch, payload, data)

    async def _on_private(self, ch: str, payload, frame: dict) -> None:
        if not isinstance(payload, dict):
            return
        self.state.ws_events[ch] = frame.get("ts", int(time.time() * 1000))
        if ch == "balance":
            avail = to_float(payload.get("available"))
            if avail:
                self.state.available = avail
            return

        if ch == "position":
            event = str(payload.get("event", "")).upper()          # [doc] OPEN/UPDATE/CLOSE
            qty = to_float(payload.get("qty"))
            if event == "CLOSE" or qty <= 0:
                prior = self.state.position or payload
                pnl = to_float(payload.get("realizedPNL") or prior.get("realizedPNL"))
                cause = self._guess_cause(prior, payload)
                self.tele.record("EXIT", symbol=str(payload.get("symbol", "")),
                                 side=str(payload.get("side", "")), qty=qty,
                                 realized_pnl=pnl, cause=cause, source="ws-position")
                self.state.position = None
                log.info("WS position CLOSE %s pnl=%s cause=%s — now flat, entries re-armed",
                         payload.get("symbol"), pnl, cause)
            else:
                self.state.position = payload
                log.info("WS position %s %s qty=%s side=%s",
                         event, payload.get("symbol"), qty, payload.get("side"))
                if str(payload.get("event", "")).upper() == "OPEN":
                    self.state.entries += 1
            return

        if ch == "order":
            status = str(payload.get("orderStatus", "")).upper()
            oid = str(payload.get("orderId", ""))
            if status in ("FILLED", "CANCELED", "PART_FILLED_CANCELED"):
                self.state.working_orders.pop(oid, None)
            else:
                self.state.working_orders[oid] = payload
            log.info("WS order %s %s %s status=%s filled_avg=%s",
                     payload.get("symbol"), payload.get("side"), oid or "-", status,
                     payload.get("averagePrice"))
            return

        if ch == "tpsl":
            # doc: data is always an OBJECT; event CREATE/UPDATE/CLOSE, status
            # NEW/CANCELED/SYSTEM_CANCELED/FILLED/FAILED. FILLED == trigger fired and the
            # child order was placed, NOT that the child order fully filled.
            status = str(payload.get("status", "")).upper()
            event = str(payload.get("event", "")).upper()
            if status == "FILLED":
                log.info("WS tpsl TRIGGERED %s (tp=%s sl=%s) — child order placed; "
                         "the fill itself arrives on `order`",
                         payload.get("symbol"), payload.get("tpPrice"), payload.get("slPrice"))
            elif status == "FAILED":
                log.warning("WS tpsl FAILED for %s — UNPROTECTED position, reconcile now",
                            payload.get("symbol"))
                await self.reconcile()
            self.tele.record("WS", symbol=str(payload.get("symbol", "")),
                             cause="TPSL_" + status, tpsl_event=event, **{
                                 k: v for k, v in payload.items() if k in
                                 ("orderId", "positionId", "tpPrice", "slPrice")})
            return

    def _guess_cause(self, prior: dict, closed: dict) -> str:
        """Label the exit using only documented fields (no invented liquidation signal —
        liquidation shows up as a position/order close, not a dedicated channel)."""
        dec_ = self.state.last_decision
        side = str((prior or closed).get("side", "")).upper()
        pnl = to_float(closed.get("realizedPNL") or prior.get("realizedPNL"))
        if dec_ and dec_.tp_price:
            hit_tp = pnl > 0 if side == "LONG" else pnl > 0
            if hit_tp:
                return "TAKE_PROFIT"
        if pnl < 0:
            return "STOP_LOSS_OR_LIQUIDATION"
        return classify_exit({"side": side, "realizedPNL": pnl})

    def _on_public(self, ch: str, payload, frame: dict) -> None:
        sym = frame.get("symbol") or ""
        if ch.startswith("depth_") and isinstance(payload, dict):
            self._book[sym] = {"bids": payload.get("b") or [], "asks": payload.get("a") or [],
                               "ts": frame.get("ts")}
        elif ch.startswith(("market_kline_", "mark_kline_")) and isinstance(payload, dict):
            # verified push shape is {o,h,l,c,b,q} with NO candle timestamp, so it can only
            # ever be a live tick overlay — never the signal source (REST kline is).
            b = self._book.setdefault(sym, {})
            b["last_kline_close"] = to_float(payload.get("c"))
            b["ts"] = frame.get("ts")
        elif ch == "tickers" and isinstance(payload, list):
            for row in payload:
                self._book[row.get("s")] = {
                    "bids": [[row.get("bd"), row.get("bv")]],
                    "asks": [[row.get("ak"), row.get("av")]], "ts": frame.get("ts")}

    def live_depth(self, symbol: str) -> Optional[dict]:
        """WS book if fresher than 3s, else None (caller falls back to REST depth)."""
        b = self._book.get(symbol)
        if b and (time.time() * 1000 - to_float(b.get("ts"))) < 3000:
            return b
        return None

    # ---------------------------------------------------------- reconcile via REST
    async def reconcile(self) -> None:
        """Called on connect/reconnect and after anomalies so REST becomes the truth."""
        def _do():
            try:
                self.state.available = self.rest.single_account(self.cfg.margin_coin)[0].get(
                    "available", self.state.available)
            except Exception as exc:   # noqa: BLE001
                log.debug("reconcile balance skipped: %s", exc)
                if self.simulated_balance is not None:
                    self.state.available = self.simulated_balance
            try:
                pos = [p for p in self.rest.pending_positions() if to_float(p.get("qty")) > 0]
                self.state.position = pos[0] if pos else None
            except Exception as exc:   # noqa: BLE001
                log.debug("reconcile positions skipped: %s", exc)
            if self.state.position:
                self.state.armed_symbol = str(self.state.position.get("symbol", ""))
        await asyncio.get_running_loop().run_in_executor(None, _do)
        log.info("reconciled from REST: available=%s position=%s",
                 self.state.available,
                 (self.state.position or {}).get("symbol") if self.state.position else "none")

    async def _on_ws_reconnect(self) -> None:
        await self.reconcile()

    # ----------------------------------------------------------------- main loop
    async def run(self) -> None:
        cfg = self.cfg
        if cfg.ws_enabled:
            from bitunix_ws import BitunixWS      # lazy: offline modes need no websockets pkg
            self._BitunixWS = BitunixWS
        else:
            self._BitunixWS = None
        await self.reconcile()
        if self.simulated_balance is not None:
            self.state.available = self.simulated_balance
            print(f"\n*** SIMULATED BALANCE {self.simulated_balance} {cfg.margin_coin} ***\n"
                  "    Live public market data (trading_pairs/tickers/kline/depth) is REAL.\n"
                  "    The balance is invented, no signed endpoint can be called, no private\n"
                  "    WebSocket can log in, and every entry attempt stops at the single-position\n"
                  "    check with code 401. This exercises the signal path only.\n")
        report = self.scanner.scan(self.state.available if self.state.available else None)
        print_startup_report(report, cfg)
        eligible = [c for c in report.candidates if c.spec.symbol]
        if not eligible:
            log.error("No symbol reaches its minimum order size with %.6f %s — stopping.",
                      report.balance, cfg.margin_coin)
            return

        tasks = []
        if cfg.ws_enabled and cfg.api_key and cfg.secret_key:
            self.ws_priv = self._BitunixWS(cfg, private=True, on_push=self._on_push,
                                    on_reconcile=self._on_ws_reconnect, name="private")
            for chn in ("balance", "position", "order"):        # tpsl is auto-pushed
                self.ws_priv.subscribe(chn)
            tasks.append(asyncio.create_task(self.ws_priv.run(), name="ws-private"))
        if cfg.ws_enabled and cfg.ws_public_enabled:
            self.ws_pub = self._BitunixWS(cfg, private=False, on_push=self._on_push, name="public")
            top = [c.spec.symbol for c in eligible[:5]]
            for s in top:
                self.ws_pub.subscribe("depth_book5", s)       # [doc] depth_book5
            # `tickers` returns every symbol BUT the doc marks args.symbol as Required, and a
            # live probe confirmed the channel stays silent unless a symbol is supplied.
            if top:
                self.ws_pub.subscribe("tickers", top[0])
            iv = WS_KLINE_SUFFIX.get(self.cfg.ltf_interval)
            if iv:   # [doc] market_kline_15min — note WS "min" vs REST "15m"
                for s in top[:2]:
                    self.ws_pub.subscribe(f"market_kline_{iv}", s)
            tasks.append(asyncio.create_task(self.ws_pub.run(), name="ws-public"))

        try:
            await self._loop(eligible)
        finally:
            for ws in (self.ws_priv, self.ws_pub):
                if ws:
                    ws.stop()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _loop(self, eligible) -> None:
        cfg = self.cfg
        # one REST cycle costs 2-3 calls per symbol (htf, ltf, depth) at 10 req/sec/IP
        budget = {c.spec.symbol: c for c in eligible}
        order = list(budget.values())
        idx = 0
        while not self._stop.is_set():
            t0 = time.monotonic()
            self.state.cycle += 1
            self.cycle_count = 0
            if getattr(self, "_max_cycles", 0) and self.state.cycle > self._max_cycles:
                log.info("reached --max-cycles=%d, stopping", self._max_cycles)
                break
            # cheap 1-call refresh so sizing/stops never use the startup-scan price
            await asyncio.get_running_loop().run_in_executor(None, self.scanner.refresh_prices)
            if not self.state.flat:
                log.info("cycle %d: position open on %s — waiting for WS/REST close (no new entry)",
                         self.state.cycle, self.state.armed_symbol or "?")
                await self._sleep_or_stop(max(2.0, cfg.poll_seconds / 4))
                continue

            # how many symbols can we afford inside one poll window?
            per_cycle = max(1, min(len(order), int(cfg.poll_seconds * 2.5) // 3))
            for _ in range(per_cycle):
                cand = order[idx % len(order)]
                idx += 1
                self.cycle_count += 1
                try:
                    decision = await self._assess(cand.spec)
                except BitunixError as exc:
                    log.warning("assess %s failed code=%s %s", cand.spec.symbol, exc.code, exc.msg)
                    if exc.code in (20012, 20015, 20001):     # not tradable / unsupported
                        log.info("dropping %s from rotation (%s)", cand.spec.symbol, exc.code)
                    continue
                except Exception as exc:   # noqa: BLE001 - keep the loop alive
                    log.warning("assess %s error: %s", cand.spec.symbol, exc)
                self.state.last_decision = decision
                if not decision.tradable:
                    self.state.blocked += 1
                    log.info("cycle %d %s", self.state.cycle, decision.summary())
                    continue
                log.info("cycle %d SIGNAL %s", self.state.cycle, decision.summary())
                if self.cfg.verbose:
                    print(explain(decision))
                await self._maybe_enter(decision)
                break                        # one entry attempt per cycle

            for problem in self.ws_health():
                if problem not in self._warned_ws:      # report the degradation once
                    self._warned_ws.add(problem)
                    log.warning("streaming degraded (continuing REST-only) — %s", problem)
                self._BitunixWS = None            # do not keep hammering a dead endpoint
                for ws in (self.ws_priv, self.ws_pub):
                    if ws and ws.fatal:
                        ws.stop()
                self.state.ws_events["degraded"] = int(time.time() * 1000)
                break
            elapsed = time.monotonic() - t0
            if elapsed < cfg.poll_seconds:
                await self._sleep_or_stop(cfg.poll_seconds - elapsed)

    async def _assess(self, spec) -> Decision:
        loop = asyncio.get_running_loop()

        def _gather():
            htf = self.rest.kline(spec.symbol, self.cfg.htf_interval, self.cfg.kline_limit)
            ltf = self.rest.kline(spec.symbol, self.cfg.ltf_interval, self.cfg.kline_limit)
            depth = self.live_depth(spec.symbol) or self.rest.depth(spec.symbol, "5")
            return htf, ltf, depth
        htf, ltf, depth = await loop.run_in_executor(None, _gather)
        # size from the same book mid the decision will use, never from the cached scan price
        bid, bq, ask, aq = best_bid_ask(depth)
        live_px = ((bid + ask) / 2.0) if (bid > 0 and ask > 0) else (spec.mark_price
                                                                    or spec.last_price)
        qty = self.executor.size_order(spec.symbol, self.state_available(),
                                       spec.effective_leverage, price=live_px)
        return self.strategy.evaluate(spec, htf, ltf, depth, qty or 0.0)

    def state_available(self) -> float:
        return self.state.available or 0.0

    async def _maybe_enter(self, decision: Decision) -> None:
        loop = asyncio.get_running_loop()
        bal = self.state_available()
        res = await loop.run_in_executor(None, self.executor.open_entry, decision, bal)
        log.info("executor: %s", res.show())
        if res.dry_run and res.raw_body:
            print("\n--- SIGNED PLACE_ORDER PAYLOAD (DRY_RUN, NOT SENT) ---")
            for k, v in res.payload_preview.get("headers", {}).items():
                print(f"  {k}: {v}")
            print(f"  POST {res.payload_preview.get('url','')}")
            print(f"  body: {res.raw_body}")
            print("--- end payload ---\n")
        if res.ok and not res.dry_run:
            self.state.entries += 0   # the WS position push is the authoritative ack
            await self.reconcile()

    def ws_health(self) -> list[str]:
        """Permanent socket failures, so the loop can degrade to REST-only explicitly."""
        out = []
        for ws in (self.ws_priv, self.ws_pub):
            if ws and ws.fatal:
                out.append(f"{ws.name}: {ws.fatal}")
        return out

    async def _sleep_or_stop(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    def request_stop(self, *_a) -> None:
        log.info("shutdown requested")
        self._stop.set()


# ----------------------------------------------------------------------------- CLI
def build(cfg: Config) -> Agent:
    rest = BitunixRest(cfg)
    scanner = SymbolScanner(rest, cfg)
    strategy = Strategy(cfg)
    tele = Telemetry(cfg.telemetry_path)
    executor = Executor(rest, cfg, scanner, tele)
    return Agent(cfg, rest, scanner, strategy, executor, tele)


def cmd_scan(cfg: Config) -> int:
    scanner = SymbolScanner(BitunixRest(cfg), cfg)
    report = scanner.scan()
    print_startup_report(report, cfg)
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--live", action="store_true", help="force DRY_RUN=false")
    pre.add_argument("--dry", action="store_true", help="force DRY_RUN=true")
    pre.add_argument("--verbose", action="store_true")
    pre.add_argument("--poll", type=float)
    pre.add_argument("--balance", type=float, help="override available balance (paper/scan)")
    ap = argparse.ArgumentParser(prog="main.py", description="Bitunix Futures agent",
                                 parents=[pre])
    ap.add_argument("command", nargs="?", default="run",
                    choices=["run", "scan", "paper", "backtest", "selftest"])
    ap.add_argument("--cycles", type=int, default=40, help="paper mode: number of cycles")
    ap.add_argument("--max-cycles", type=int, default=0,
                    help="run mode: stop after N live polling cycles (0 = forever)")
    args = ap.parse_args(argv)

    cfg = Config.from_env()
    if args.live:
        cfg.dry_run = False
    if args.dry:
        cfg.dry_run = True
    cfg.verbose = args.verbose
    if args.poll:
        cfg.poll_seconds = args.poll
    cfg.validate()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)-18s %(message)s",
    )
    log.info("mode  : %s", cfg.mask())
    log.info("docs  : verified against https://www.bitunix.com/api-docs/futures (see VERIFICATION.md)")

    if args.command == "selftest":
        import selftest
        return selftest.run()
    if args.command == "run" and args.balance is not None:
        agent = build(cfg)
        agent.simulated_balance = args.balance
        if args.max_cycles:
            agent._max_cycles = args.max_cycles
        loop = asyncio.new_event_loop(); asyncio.set_event_loop(loop)
        for sig_ in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig_, agent.request_stop)
            except (NotImplementedError, RuntimeError):
                pass
        try:
            loop.run_until_complete(agent.run())
        except KeyboardInterrupt:
            agent.request_stop()
        finally:
            loop.run_until_complete(loop.shutdown_asyncgens())
            agent.tele.print_rollup()
            loop.close()
        return 0

    if args.command == "scan":
        if args.balance is not None:
            rep = SymbolScanner(BitunixRest(cfg), cfg).scan(balance=args.balance)
            print_startup_report(rep, cfg)
            return 0
        return cmd_scan(cfg)
    if args.command == "paper":
        import paper
        return paper.run(cfg, balance_override=args.balance, cycles=args.cycles)
    if args.command == "backtest":
        import paper
        return paper.backtest(cfg, balance_override=args.balance)

    agent = build(cfg)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    for s in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(s, agent.request_stop)
        except (NotImplementedError, RuntimeError):
            pass
    try:
        loop.run_until_complete(agent.run())
    except KeyboardInterrupt:
        agent.request_stop()
    except BitunixError as exc:
        log.error("fatal API error: %s", exc)
        return 1
    finally:
        loop.run_until_complete(loop.shutdown_asyncgens())
        agent.tele.print_rollup()
        loop.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
