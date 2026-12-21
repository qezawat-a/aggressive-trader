"""Order execution — single-position, isolated margin, verified max leverage, TP/SL attached.

Order of operations per entry attempt (all paths/enums are the verified ones):

  1. GET  /api/v1/futures/account                    -> live available balance
  2. GET  /api/v1/futures/position/get_pending_positions  -> refuse if ANY position exists
  3. GET  /api/v1/futures/trade/get_pending_orders   -> refuse if an entry order is working
  4. GET  /api/v1/futures/account/position_mode      -> ONE_WAY (no tradeSide) vs HEDGE (tradeSide=OPEN)
  5. POST /api/v1/futures/account/change_margin_mode  {marginMode:"ISOLATION"}   [only if flat]
  6. POST /api/v1/futures/account/change_leverage     {leverage:<symbol maxLeverage>}
  7. POST /api/v1/futures/trade/place_order           {..., tpPrice, slPrice, ...}

DRY_RUN stops at step 7 and logs the fully signed payload instead of sending it.

Why margin mode is changed only while flat: the docs for change_margin_mode state
"This interface cannot be used when the users have an open position or an order"
(also error 20006).
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass, field
import requests

from typing import Optional

from bitunix_rest import BitunixError, BitunixRest, to_float
from config import Config
from strategy import Decision
from symbol_scanner import SymbolScanner, dec


def _snap_clamp(sl_px, entry, risk, action, tick, precision):
    """Move the stop to a tick-expressible level strictly between entry and liquidation."""
    import math
    t = tick or 10 ** -max(int(precision), 0)
    target = (entry - risk) if action == "LONG" else (entry + risk)
    if action == "LONG":
        v = math.ceil(target / t) * t        # snap toward entry -> stays above liq
        if v >= entry:
            v = entry - t
    else:
        v = math.floor(target / t) * t
        if v <= entry:
            v = entry + t
    return f"{v:.{max(int(precision), 0)}f}"

log = logging.getLogger("bitunix.executor")


@dataclass
class ExecResult:
    ok: bool
    dry_run: bool
    reason: str = ""
    order_id: str = ""
    client_id: str = ""
    payload_preview: dict = field(default_factory=dict)
    raw_body: str = ""
    position_id: str = ""
    error: Optional[dict] = None

    def show(self) -> str:
        if self.dry_run:
            return f"DRY-RUN {self.reason}"
        return f"{'OK' if self.ok else 'FAIL'} order={self.order_id} {self.reason}"


class Executor:
    def __init__(self, rest: BitunixRest, cfg: Config, scanner: SymbolScanner,
                 telemetry=None):
        self.rest = rest
        self.cfg = cfg
        self.scanner = scanner
        self.telemetry = telemetry

    # ----------------------------------------------------- single-position guard
    def exposure(self) -> dict:
        """Return {'positions': [...], 'orders': [...], 'busy': bool}.

        Any non-zero qty position OR any working order blocks a new entry — this is the
        "single position mode" rule from the spec, enforced from REST truth (never from
        local memory alone).
        """
        positions = []
        for p in self.rest.pending_positions():
            if to_float(p.get("qty")) > 0:
                positions.append(p)
        orders = []
        data = self.rest.pending_orders(status="NEW")
        for o in (data.get("orderList") or []):
            if o.get("status") in ("INIT", "NEW", "PART_FILLED"):
                orders.append(o)
        return {"positions": positions, "orders": orders,
                "busy": bool(positions or orders)}

    def ensure_margin_and_leverage(self, symbol: str, leverage: int) -> tuple[list[str], int]:
        """Switch to ISOLATION + requested leverage, then READ BACK what was applied.

        Returns (notes, applied_leverage). Reading back matters: Bitunix caps leverage per
        position tier, so the applied value can be lower than the requested maxLeverage, and
        a lower applied leverage means liquidation happens SOONER than the strategy assumed.
        Trusting the request instead of the readback is how a "stop inside liquidation"
        guarantee silently becomes false.
        """
        notes: list[str] = []
        applied = 0
        try:
            cur = self.rest.leverage_margin_mode(symbol, self.cfg.margin_coin) or {}
        except BitunixError as exc:
            notes.append(f"read settings failed ({exc.code}); will still attempt set")
            cur = {}
        # [doc] ISOLATION | CROSS — never "ISOLATED". CROSS lets the whole balance back the
        # position, so the liquidation distance is equity/notional rather than 1/L.
        want_mode = str(getattr(self.cfg, "margin_mode", "CROSS")).upper()
        assert want_mode in ("ISOLATION", "CROSS"), want_mode
        applied = int(to_float(cur.get("leverage"), 0))
        if str(cur.get("marginMode", "")).upper() != want_mode:
            if self.cfg.dry_run:
                notes.append(f"DRY_RUN: would POST change_margin_mode {want_mode} for {symbol}")
            else:
                try:
                    self.rest.change_margin_mode(symbol, want_mode, self.cfg.margin_coin)
                    notes.append(f"marginMode -> {want_mode}")
                except BitunixError as exc:
                    # 20006 = open orders block it; anything else is logged and we continue,
                    # because the order itself will fail loudly if leverage is wrong.
                    notes.append(f"change_margin_mode rejected code={exc.code} ({exc.msg[:60]})")
        if applied != int(leverage):
            if self.cfg.dry_run:
                notes.append(f"DRY_RUN: would POST change_leverage {leverage} for {symbol}")
                applied = int(leverage)
            else:
                try:
                    back = self.rest.change_leverage(symbol, int(leverage),
                                                     self.cfg.margin_coin) or {}
                    got = back[0] if isinstance(back, list) and back else back
                    applied = int(to_float((got or {}).get("leverage"), leverage))
                    notes.append(f"change_leverage -> {applied}x (requested {leverage}x)")
                except BitunixError as exc:
                    notes.append(f"change_leverage rejected code={exc.code} ({exc.msg[:60]})")
                # belt and braces: confirm via the dedicated read endpoint
                try:
                    check = self.rest.leverage_margin_mode(symbol, self.cfg.margin_coin) or {}
                    now = int(to_float(check.get("leverage"), 0))
                    if now:
                        applied = now
                except BitunixError:
                    pass
        return notes, applied

    def hedge_mode(self) -> bool:
        try:
            return self.rest.position_mode() == "HEDGE"
        except BitunixError:
            return False

    # ---------------------------------------------------------------- sizing
    def size_order(self, symbol: str, balance: float, leverage: int,
                   price: Optional[float] = None) -> Optional[float]:
        """~96% of *current* available balance x effective leverage, floored to the qty step.

        Pass `price` (the live book mid) so the sized notional is denominated in the price the
        order will actually trade at.
        """
        cand = self.scanner.size_for(symbol, balance, leverage, price=price)
        return cand.order_qty if cand else None

    # -------------------------------------------------------------- entry
    def open_entry(self, decision: Decision, balance: float) -> ExecResult:
        spec = self.scanner.specs.get(decision.symbol)
        if spec is None:
            return ExecResult(False, self.cfg.dry_run, reason="symbol not in scanner cache")
        if not decision.tradable:
            return ExecResult(False, self.cfg.dry_run, reason="decision is HOLD")

        try:
            exp = self.exposure()
        except BitunixError as exc:
            return ExecResult(False, self.cfg.dry_run, reason=f"exposure read failed: {exc}")
        if exp["busy"]:
            kinds = [f"position {p.get('symbol')} qty={p.get('qty')}" for p in exp["positions"]]
            kinds += [f"order {o.get('symbol')} {o.get('status')}" for o in exp["orders"]]
            return ExecResult(False, self.cfg.dry_run,
                              reason="single-position rule: already open -> " + "; ".join(kinds[:4]))

        if balance < self.cfg.min_free_margin_usdt:
            return ExecResult(False, self.cfg.dry_run,
                              reason=f"balance {balance:.4f} below min_free_margin "
                                     f"{self.cfg.min_free_margin_usdt}")

        qty = self.size_order(spec.symbol, balance, spec.effective_leverage,
                              price=decision.entry_ref)
        if qty is None:
            return ExecResult(False, self.cfg.dry_run,
                              reason=f"cannot size to >= minTradeVolume {spec.min_trade_volume}")
        ref = decision.entry_ref or (spec.last_price or 0.0)
        if ref <= 0:
            return ExecResult(False, self.cfg.dry_run, reason="no reference price for sizing")
        lev = max(spec.effective_leverage, 1)
        need_margin = qty * ref / lev
        need_fees = qty * ref * self.cfg.min_taker_fee_rate
        if need_margin + need_fees > balance:
            return ExecResult(False, self.cfg.dry_run,
                              reason=(f"PRE-FLIGHT veto: qty {qty} @ {ref:.6g} needs "
                                      f"{need_margin + need_fees:.6f} margin+fees but only "
                                      f"{balance:.6f} available (would be error 20003)"))
        mode = str(getattr(self.cfg, "margin_mode", "CROSS")).upper()
        # Tier sanity: confirm the notional we are about to send still sits in a tier whose
        # ceiling allows this leverage. If the tier ceiling is lower, liquidation is closer
        # than the strategy's tier-1 arithmetic assumed, so re-check before submitting.
        ceiling = spec.tier_leverage_ceiling(qty * ref)
        if ceiling and ceiling < spec.effective_leverage:
            real = (spec.liquidation_distance_pct(mode, balance, qty * ref)
                    if mode == "CROSS"
                    else max(0.0, (1.0 / ceiling) - spec.maint_margin_rate))
            log.warning("%s: notional %.2f falls in a tier capped at %dx (assumed %dx); "
                        "liquidation distance shrinks to %.4f", spec.symbol,
                        qty * ref, ceiling, spec.effective_leverage, real)
            if decision.sl_distance_pct > real:   # doc rule: only block if the stop reaches liq
                return ExecResult(False, self.cfg.dry_run,
                                  reason=(f"PRE-FLIGHT veto: at {qty * ref:.2f} notional the "
                                          f"tier ceiling is {ceiling}x, so liquidation is only "
                                          f"{real:.3%} away and a {decision.sl_distance_pct:.3%} "
                                          f"stop would not fit"))
        # Invariant from the brief: notional must never exceed buffer x balance x leverage.
        cap = self.cfg.trade_buffer * balance * lev
        if qty * ref > cap * 1.000001:
            return ExecResult(False, self.cfg.dry_run,
                              reason=(f"PRE-FLIGHT veto: notional {qty * ref:.6f} exceeds the "
                                      f"{cap:.6f} allowed by {self.cfg.trade_buffer:.0%} x "
                                      f"{balance:.6f} x {lev}x"))
        if spec.max_market_order_volume and qty > spec.max_market_order_volume:
            return ExecResult(False, self.cfg.dry_run,
                              reason=f"qty {qty} exceeds maxMarketOrderVolume "
                                     f"{spec.max_market_order_volume}")

        notes, applied = self.ensure_margin_and_leverage(spec.symbol, spec.leverage)
        spec.applied_leverage = applied or spec.leverage

        # ---------------------------------------------------------------- pre-flight veto
        # Re-derive the liquidation distance from the leverage the account ACTUALLY has set,
        # then require the stop to sit strictly inside it. This runs on EVERY entry, not only
        # when the leverage changed — a stale assumption here is exactly what turns a
        # "protected" position into error 30024/30025 or a liquidation.
        verified_liq = spec.liquidation_distance_pct(
            mode, balance, (decision.entry_ref or spec.last_price) * qty)
        if verified_liq <= 0:
            return ExecResult(False, self.cfg.dry_run,
                              reason=(f"cannot compute a liquidation distance for {spec.symbol} "
                                      f"at {spec.applied_leverage}x with mmr "
                                      f"{spec.maint_margin_rate}"))
        entry_ref = decision.entry_ref or 0.0
        liq_px = (entry_ref * (1 - verified_liq) if decision.action == "LONG"
                  else entry_ref * (1 + verified_liq))
        sl_px = decision.sl_price
        # Docs 30024/30025: the LONG stop must be ABOVE liqPrice, the SHORT stop BELOW it.
        outside = ((decision.action == "LONG" and sl_px <= liq_px)
                   or (decision.action == "SHORT" and sl_px >= liq_px))
        if outside:
            # Re-clamp into the verified window instead of giving up: the leverage the exchange
            # actually applied may be lower than assumed, which moves liquidation CLOSER.
            legal = verified_liq * self.cfg.liq_safety_fraction
            tick = spec.price_tick or 0.0
            new_dist = min(decision.sl_distance_pct, legal)
            min_frac = (tick / entry_ref) if entry_ref > 0 else 0.0
            if new_dist <= min_frac:
                return ExecResult(False, self.cfg.dry_run,
                                  reason=(f"PRE-FLIGHT: applied {spec.applied_leverage}x puts "
                                          f"liquidation at {liq_px:.6g}, only {verified_liq:.3%} "
                                          f"away — no price tick fits between entry and liq"))
            risk = entry_ref * new_dist
            snapped = _snap_clamp(sl_px, entry_ref, risk, decision.action, tick,
                                  spec.quote_precision)
            log.warning("%s: stop re-clamped %.6g -> %.6g (applied leverage %dx moved "
                        "liquidation closer; documented window 30024/30025)",
                        spec.symbol, sl_px, snapped, spec.applied_leverage)
            decision.sl_price = float(snapped)
            decision.sl_price_str = str(snapped)
            decision.sl_distance_pct = new_dist
            decision.stop_clamped = True
        if decision.liq_distance_pct and abs(decision.liq_distance_pct - verified_liq) > 1e-9:
            log.info("%s: liquidation distance refined %.4f -> %.4f after leverage read-back",
                     spec.symbol, decision.liq_distance_pct, verified_liq)
        is_hedge = self.hedge_mode()
        qty_s = dec(qty, spec.base_precision)
        client_id = f"bu{int(time.time())}{uuid.uuid4().hex[:10]}"

        side = "BUY" if decision.action == "LONG" else "SELL"      # [doc] BUY|SELL
        payload_kwargs = dict(
            symbol=spec.symbol,
            side=side,
            order_type="MARKET",                                    # [doc] LIMIT|MARKET
            qty=qty_s,
            trade_side="OPEN" if is_hedge else None,                # hedge-mode-only field
            effect=None,                                            # docs: required for LIMIT
            reduce_only=False,
            client_id=client_id,
            # --- TP/SL attached on the entry order, exactly as documented ---------
            tp_price=decision.tp_price_str,
            tp_stop_type="MARK_PRICE",                              # [doc] MARK_PRICE|LAST_PRICE
            tp_order_type="MARKET",
            tp_order_price=None,
            sl_price=decision.sl_price_str,
            sl_stop_type="MARK_PRICE",
            sl_order_type="MARKET",
            sl_order_price=None,
        )

        if self.cfg.dry_run:
            preview = self.rest.place_order(preview_only=True, **payload_kwargs)
            log.info("DRY_RUN — signed PLACE_ORDER payload not sent:\n%s\n%s",
                     json.dumps(preview["headers"], indent=2), preview["raw_body"])
            for n in notes:
                log.info("  note: %s", n)
            return ExecResult(True, True, reason=f"[dry] MARKET {side} {spec.symbol} qty={qty_s}",
                              payload_preview=preview, raw_body=preview["raw_body"],
                              client_id=client_id)

        try:
            data = self.rest.place_order(**payload_kwargs) or {}
        except BitunixError as exc:
            log.error("place_order failed code=%s msg=%s", exc.code, exc.msg)
            return ExecResult(False, False, reason=f"rejected code={exc.code}: {exc.msg}",
                              error={"code": exc.code, "msg": exc.msg}, client_id=client_id)
        except (requests.RequestException, OSError) as exc:
            # transport failure AFTER we intended to send: state is UNKNOWN. Never auto-retry
            # place_order (docs error 30042 clientId duplicate aside, it is not idempotent).
            log.error("place_order transport failure: %s — reconcile before retrying", exc)
            return ExecResult(False, False, reason=f"transport error: {exc}",
                              client_id=client_id)

        res = ExecResult(True, False, reason=f"MARKET {side} {spec.symbol} qty={qty_s}",
                         order_id=str(data.get("orderId", "")),
                         client_id=str(data.get("clientId", client_id)))
        if self.telemetry:
            self.telemetry.record("ENTRY", spec.symbol, side, qty_s, decision, res)
        return res

    # ------------------------------------------------------------- protective TP/SL
    def attach_position_tp_sl(self, symbol: str, position_id: str,
                              decision: Decision) -> ExecResult:
        """Backup protective leg via the documented *position* TP/SL endpoint
        (POST /api/v1/futures/tpsl/position/place_order — one per position, market-closes
        the position on trigger). Used when the entry order did not carry TP/SL."""
        if self.cfg.dry_run:
            preview = self.rest.place_position_tp_sl(
                symbol=symbol, position_id=position_id,
                tp_price=decision.tp_price_str, sl_price=decision.sl_price_str,
                preview_only=True)
            log.info("DRY_RUN — signed TPSL payload not sent:\n%s", preview["raw_body"])
            return ExecResult(True, True, reason="[dry] position tp/sl",
                              payload_preview=preview, raw_body=preview["raw_body"])
        try:
            data = self.rest.place_position_tp_sl(
                symbol=symbol, position_id=position_id,
                tp_price=decision.tp_price_str, sl_price=decision.sl_price_str) or {}
            return ExecResult(True, False, reason="position tp/sl attached",
                              order_id=str(data.get("orderId", "")))
        except BitunixError as exc:
            return ExecResult(False, False, reason=f"tpsl rejected code={exc.code}: {exc.msg}",
                              error={"code": exc.code, "msg": exc.msg})

    # ------------------------------------------------------------- flat/close
    def close_all(self, symbol: Optional[str] = None) -> list[ExecResult]:
        """flash_close_position per positionId (5 req/sec/uid documented)."""
        out: list[ExecResult] = []
        for p in self.rest.pending_positions(symbol):
            pid = str(p.get("positionId", ""))
            if not pid or to_float(p.get("qty")) <= 0:
                continue
            if self.cfg.dry_run:
                prev = self.rest.flash_close_position(pid, preview_only=True)
                log.info("DRY_RUN — would flash_close positionId=%s body=%s",
                         pid, prev["raw_body"])
                out.append(ExecResult(True, True, reason=f"[dry] close {pid}",
                                      payload_preview=prev, raw_body=prev["raw_body"]))
                continue
            try:
                self.rest.flash_close_position(pid)
                out.append(ExecResult(True, False, reason=f"closed {pid}", position_id=pid))
            except BitunixError as exc:
                out.append(ExecResult(False, False, reason=f"close failed {exc.code}",
                                      position_id=pid))
        return out
