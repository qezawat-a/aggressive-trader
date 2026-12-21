"""Deterministic fake Bitunix exchange + paper ledger.

Purpose: exercise the REAL scanner / strategy / executor code paths with zero network
dependency (offline) or with REAL candles replayed from the public endpoints, using a
micro balance (e.g. 0.09 USDT) and never sending an order anywhere.

`FakeRest` duck-types exactly the BitunixRest methods that SymbolScanner, Executor and
Agent call, so `main.py paper` runs the same production code with a swapped transport.
"""
from __future__ import annotations

import json
import logging
import os
import zlib
import random
import time
from dataclasses import dataclass
from typing import Optional

from bitunix_rest import BitunixRest, to_float
from bitunix_rest import BitunixError
from config import Config
from executor import Executor
from strategy import Strategy, explain
from symbol_scanner import SymbolScanner, print_startup_report
from telemetry import Telemetry

log = logging.getLogger("bitunix.paper")

DEFAULT_SPREAD_BPS = 6.0


@dataclass
class SimPosition:
    symbol: str
    side: str                 # BUY | SELL
    qty: float
    entry: float
    leverage: int
    margin: float
    liq_price: float
    tp: float = 0.0
    sl: float = 0.0
    unrealized: float = 0.0
    position_id: str = ""
    order_id: str = ""
    opened_at: int = 0


BAR_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000, "1h": 3_600_000}


def _t(candle: dict) -> int:
    try:
        return int(float(candle.get("time", 0)))
    except (TypeError, ValueError):
        return 0


class FakeRest:
    """In-memory exchange: synthetic price path, isolated-margin accounting, taker fees."""

    def __init__(self, cfg: Config, specs: list[dict], balance: float = 0.09,
                 taker_fee: float = 0.0005, spread_bps: float = DEFAULT_SPREAD_BPS,
                 seed: int = 7, depth_thinness: float = 400.0):
        self.cfg = cfg
        self._seed = int(seed)
        self._margin_mode: dict[str, str] = {}
        self.rng = random.Random(seed)
        self.taker_fee = taker_fee
        self.spread_bps = spread_bps
        self.depth_thinness = depth_thinness
        self.balance = balance
        self.start_balance = balance
        self.positions: dict[str, SimPosition] = {}
        self.orders: list[dict] = []
        self.closed: list[dict] = []
        self.calls = {"place_order": 0, "change_margin_mode": 0, "change_leverage": 0}
        self.prices: dict[str, float] = {}
        # per-symbol APPLIED leverage (docs: tier tables cap leverage by position size)
        self._lev: dict[str, int] = {s["symbol"]: int(s["maxLeverage"]) for s in specs}
        self.spec_by_sym = {s["symbol"]: s for s in specs}
        for s in specs:
            self.prices[s["symbol"]] = float(s.get("_seed_price", 1.0))
        self._series: dict[str, list[dict]] = {}      # key: f"{symbol}:{interval}"
        self._ltf = cfg.ltf_interval
        self._asof: dict[str, int] = {}                # key: symbol -> exclusive max candle time
        self.tiers: dict[str, list[dict]] = {}

    # ------------------------------------------------- BitunixRest surface (reads)
    def trading_pairs(self, symbols=None) -> list[dict]:
        out = []
        for s in self.spec_by_sym.values():
            row = {k: v for k, v in s.items() if not k.startswith("_")}
            out.append(row)
        return out

    def tickers(self, symbols=None) -> list[dict]:
        out = []
        for sym, px in self.prices.items():
            s = self.spec_by_sym[sym]
            out.append({"symbol": sym, "markPrice": str(px), "lastPrice": str(px),
                        "open": str(px), "last": str(px),
                        "quoteVol": str(s.get("_quote_vol", 1_000_000)),
                        "baseVol": str(s.get("_quote_vol", 1e6) / max(px, 1e-9)),
                        "high": str(px * 1.01), "low": str(px * 0.99)})
        return out

    def position_tiers(self, symbol: str) -> list[dict]:
        if symbol in self.tiers:
            return self.tiers[symbol]
        s = self.spec_by_sym[symbol]
        lev = int(s["maxLeverage"])
        base_mmr = max(0.0005, 0.5 / lev * 0.1)
        return [{"symbol": symbol, "level": 1, "startValue": "0", "endValue": "50000",
                 "leverage": lev, "maintenanceMarginRate": f"{base_mmr:.6f}"}]

    def single_account(self, margin_coin: str = "USDT") -> list[dict]:
        return [{"marginCoin": margin_coin, "available": f"{self.balance:.8f}",
                 "frozen": "0", "margin": f"{sum(p.margin for p in self.positions.values()):.8f}",
                 "positionMode": "ONE_WAY", "crossUnrealizedPNL": "0",
                 "isolationUnrealizedPNL": "0", "bonus": "0"}]

    def position_mode(self) -> str:
        return "ONE_WAY"

    def leverage_margin_mode(self, symbol: str, margin_coin: str = "USDT") -> dict:
        return {"symbol": symbol, "marginCoin": margin_coin,
                "leverage": int(self._lev.get(symbol,
                                       int(self.spec_by_sym[symbol]["maxLeverage"]))),
                "marginMode": self._margin_mode.get(symbol, "CROSS")}

    def kline(self, symbol: str, interval: str, limit: int = 100,
              end_time: Optional[int] = None, ktype: str = "LAST_PRICE") -> list[dict]:
        """As-of slice honouring `self._asof[symbol]`, so replay never peeks ahead.

        Timestamp-based (not positional) because 5m and 15m series have different lengths;
        one shared index would silently desynchronise the two timeframes.
        """
        series = self.series(symbol, interval)
        cut = self._asof.get(symbol)
        if cut is not None:
            # a candle is only visible once it has CLOSED, per-interval — otherwise the 15m
            # series would leak a still-forming candle and the backtest would peek ahead
            dur = BAR_MS.get(interval, 300_000)
            series = [c for c in series if _t(c) + dur <= cut]
        return series[-limit:] if limit else series

    def set_asof(self, symbol: str, exclusive_time_ms: int) -> None:
        self._asof[symbol] = int(exclusive_time_ms)

    def series(self, symbol: str, interval: str) -> list[dict]:
        key = f"{symbol}:{interval}"
        if key not in self._series:
            self._series[key] = self._synthetic(symbol, interval, 240)
        return self._series[key]

    def bars(self, symbol: str, interval: str) -> list[dict]:
        return self.series(symbol, interval)

    def depth(self, symbol: str, limit: str = "15") -> dict:
        """Top-of-book sized from the contract's real 24h turnover.

        Level notional ~= quoteVol(24h) / 288 five-min buckets / `depth_thinness`.
        Illiquid contracts therefore fail the liquidity gate for the same reason they
        would live, instead of being handed an arbitrary $5 of size.
        """
        px = self.prices[symbol]
        spec = self.spec_by_sym[symbol]
        qv = to_float(spec.get("_quote_vol"), 1e6) or 1e6
        lvl_notional = max(qv / 288.0 / self.depth_thinness, px * to_float(spec.get("minTradeVolume"), 1))
        half = px * self.spread_bps / 20_000.0
        bid, ask = px - half, px + half
        tick = 10 ** -int(spec["quotePrecision"])
        n = 15 if limit == "max" else min(int(to_float(limit, 5)) or 5, 50)
        bq = lvl_notional / max(bid, 1e-12)
        aq = lvl_notional / max(ask, 1e-12)
        return {"bids": [[f"{bid - i * tick:.6g}", f"{bq * (1 + i * 0.15):.6g}"] for i in range(n)],
                "asks": [[f"{ask + i * tick:.6g}", f"{aq * (1 + i * 0.15):.6g}"] for i in range(n)]}

    def pending_positions(self, symbol: Optional[str] = None) -> list[dict]:
        rows = []
        for p in self.positions.values():
            if symbol and p.symbol != symbol:
                continue
            rows.append({"positionId": p.position_id, "symbol": p.symbol,
                         "qty": f"{p.qty}", "side": "LONG" if p.side == "BUY" else "SHORT",
                         "marginMode": "ISOLATION", "positionMode": "ONE_WAY",
                         "leverage": p.leverage, "margin": f"{p.margin:.8f}",
                         "liqPrice": f"{p.liq_price:.8g}", "avgOpenPrice": f"{p.entry:.8g}",
                         "realizedPNL": "0", "unrealizedPNL": "0", "fee": "0", "funding": "0"})
        return rows

    def pending_orders(self, symbol: Optional[str] = None, status: str = "NEW",
                       limit: int = 100) -> dict:
        return {"orderList": [o for o in self.orders if o["status"] in ("NEW", "PART_FILLED")],
                "total": len(self.orders)}

    def order_detail(self, order_id=None, client_id=None) -> dict:
        for o in self.orders:
            if o.get("orderId") == order_id or o.get("clientId") == client_id:
                return o
        return {}

    # ------------------------------------------------ BitunixRest surface (writes)
    def change_margin_mode(self, symbol: str, margin_mode: str = "ISOLATION",
                           margin_coin: str = "USDT") -> dict:
        self.calls["change_margin_mode"] += 1
        assert margin_mode in ("ISOLATION", "CROSS"), f"bad marginMode {margin_mode}"
        self._margin_mode[symbol] = margin_mode
        return {"symbol": symbol, "marginMode": margin_mode, "marginCoin": margin_coin}

    def change_leverage(self, symbol: str, leverage: int, margin_coin: str = "USDT") -> dict:
        self.calls["change_leverage"] += 1
        spec = self.spec_by_sym[symbol]
        want = int(leverage)
        if want > int(spec["maxLeverage"]) or want < int(spec.get("minLeverage", 1)):
            raise BitunixError(20005, f"simulated: invalid leverage {want} for {symbol} "
                           f"(allowed {spec.get('minLeverage', 1)}-{spec['maxLeverage']})",
                           path="/account/change_leverage")
        # simulate the documented tier ceiling: a position whose notional leaves tier 1 can
        # only be levered as high as that tier allows.
        cap = int(self.tiers.get(symbol, [{}])[0].get("leverage", spec["maxLeverage"]))
        applied = min(want, cap) if cap else want
        self._lev[symbol] = applied
        if applied != want:
            log.info("sim: %s requested %dx but tier ceiling applied %dx", symbol, want, applied)
        return {"symbol": symbol, "leverage": applied, "marginCoin": margin_coin}

    def flash_close_position(self, position_id: str) -> dict:
        self._close(position_id, cause="MANUAL", px=self.prices[
            self.positions[position_id].symbol] if position_id in self.positions else 0.0)
        return {"positionId": position_id}

    def close_all_position(self, symbol: Optional[str] = None) -> str:
        for pid in list(self.positions):
            if not symbol or self.positions[pid].symbol == symbol:
                self.flash_close_position(pid)
        return ""

    def place_order(self, *, symbol, side, order_type, qty, price=None, trade_side=None,
                    position_id=None, effect=None, reduce_only=None, client_id=None,
                    tp_price=None, tp_stop_type=None, tp_order_type=None, tp_order_price=None,
                    sl_price=None, sl_stop_type=None, sl_order_type=None, sl_order_price=None,
                    preview_only=False, **_kw) -> dict:
        body = {k: v for k, v in {
            "symbol": symbol, "side": side, "orderType": order_type, "qty": qty,
            "price": price, "tradeSide": trade_side, "positionId": position_id,
            "effect": effect, "reduceOnly": reduce_only, "clientId": client_id,
            "tpPrice": tp_price, "tpStopType": tp_stop_type, "tpOrderType": tp_order_type,
            "tpOrderPrice": tp_order_price, "slPrice": sl_price, "slStopType": sl_stop_type,
            "slOrderType": sl_order_type, "slOrderPrice": sl_order_price}.items() if v is not None}
        if preview_only:
            return {"method": "POST", "url": "<fake>/api/v1/futures/trade/place_order",
                    "headers": {"api-key": "DRY", "nonce": "DRY", "timestamp": "0",
                                "sign": "DRY-RUN-NO-SIGNATURE",
                                "Content-Type": "application/json", "language": "en-US"},
                    "raw_body": json.dumps(body, separators=(",", ":"), ensure_ascii=False)}
        assert side in ("BUY", "SELL"), side
        assert order_type in ("LIMIT", "MARKET"), order_type
        if tp_stop_type:
            assert tp_stop_type in ("MARK_PRICE", "LAST_PRICE"), tp_stop_type
        if sl_stop_type:
            assert sl_stop_type in ("MARK_PRICE", "LAST_PRICE"), sl_stop_type
        if self.positions:
            raise BitunixError(20002, "simulated: single position limit reached",
                       path="/api/v1/futures/trade/place_order")
        q = to_float(qty)
        spec = self.spec_by_sym[symbol]
        if q < to_float(spec["minTradeVolume"]):
            raise BitunixError(30017, f"simulated: qty {q} < minTradeVolume {spec['minTradeVolume']}",
                               path="/trade/place_order")
        px = self.prices[symbol] if order_type == "MARKET" else to_float(price)
        notional = q * px
        # USE THE APPLIED LEVERAGE — this was the bug: the sim levered at maxLeverage while
        # the strategy assumed a capped leverage, so the liquidation gate passed on paper
        # and would have been wrong live.
        lev = int(self._lev.get(symbol, int(spec["maxLeverage"]))) or int(spec["maxLeverage"])
        margin = notional / lev
        fees = notional * self.taker_fee
        if margin + fees > self.balance:
            raise BitunixError(20003, f"simulated: insufficient balance "
                                      f"(need {margin + fees:.8f}, have {self.balance:.8f})",
                               path="/trade/place_order")
        self.balance -= (margin + fees)
        mmr = to_float(self.position_tiers(symbol)[0]["maintenanceMarginRate"])
        liq = px * (1 - 1 / lev + mmr) if side == "BUY" else px * (1 + 1 / lev - mmr)
        pid = f"sim{len(self.closed) + len(self.positions) + 1:06d}"
        self.positions[pid] = SimPosition(
            symbol=symbol, side=side, qty=q, entry=px, leverage=lev, margin=margin,
            liq_price=liq, tp=to_float(tp_price), sl=to_float(sl_price),
            position_id=pid, order_id=f"o{pid}", opened_at=int(time.time() * 1000))
        self.orders.append({"orderId": f"o{pid}", "clientId": client_id or "", "symbol": symbol,
                            "side": side, "qty": qty, "status": "FILLED", "price": str(px),
                            "tpPrice": tp_price, "slPrice": sl_price})
        self.calls["place_order"] += 1
        return {"orderId": f"o{pid}", "clientId": client_id or ""}

    # --------------------------------------------------------------- simulation
    def _synthetic(self, symbol: str, interval: str, n: int) -> list[dict]:
        """Regime-switching random walk with volume, so trend/reclaim/volume gates can
        genuinely pass sometimes (a pure walk would make every gate fail forever)."""
        step = {"5m": 300, "15m": 900}.get(interval, 900)
        # stable seed: Python's hash() is randomised per process (PYTHONHASHSEED), which
        # would silently break reproducibility between runs. crc32 is stable.
        rng = random.Random((zlib.crc32(symbol.encode()) ^ zlib.crc32(interval.encode())
                             ^ (self._seed & 0xFFFF)) & 0x7FFFFFFF)
        px = self.prices.get(symbol, 1.0)
        base_vol = float(self.spec_by_sym[symbol].get("_quote_vol", 1e6)) / 288 / max(px, 1e-9)
        out: list[dict] = []
        t = int(time.time() * 1000) - step * 1000 * (n + 1)
        drift = 0.0
        for i in range(n):
            if i % 55 == 0:
                drift = rng.choice([0.0022, 0.0035, -0.0022, -0.0035])
            shock = rng.gauss(0, 0.0016)
            o = px
            px = max(px * (1 + drift * 0.15 + shock), 1e-6)
            hi = max(o, px) * (1 + abs(rng.gauss(0, 0.0015)))
            lo = min(o, px) * (1 - abs(rng.gauss(0, 0.0015)))
            move = abs(drift) + abs(shock)
            vol = base_vol * (1 + abs(rng.gauss(0, 0.35))) * (1.0 + 6.0 * move)
            pr = int(self.spec_by_sym[symbol]["quotePrecision"])
            out.append({"open": f"{o:.{pr}f}", "high": f"{hi:.{pr}f}", "low": f"{lo:.{pr}f}",
                        "close": f"{px:.{pr}f}", "baseVol": f"{vol:.4f}",
                        "quoteVol": f"{vol * px:.4f}", "time": str(t)})
            t += step * 1000
        self.prices[symbol] = px
        return out

    def set_series(self, symbol: str, interval: str, candles: list[dict]) -> None:
        """Inject REAL candles (from the live public kline endpoint) for replay."""
        if not candles:
            return
        self._series[f"{symbol}:{interval}"] = list(candles)
        self.prices[symbol] = to_float(candles[-1]["close"])

    def advance(self, symbol: str, high: float, low: float, close: float) -> list[dict]:
        """Walk one candle forward and resolve TP / SL / liquidation on any open position."""
        hits: list[dict] = []
        for pid, p in list(self.positions.items()):
            if p.symbol != symbol:
                continue
            long = p.side == "BUY"
            liq_hit = (long and low <= p.liq_price) or (not long and high >= p.liq_price)
            sl_hit = p.sl > 0 and ((long and low <= p.sl) or (not long and high >= p.sl))
            tp_hit = p.tp > 0 and ((long and high >= p.tp) or (not long and low <= p.tp))
            if liq_hit:
                hits.append(self._close(pid, "LIQUIDATION", p.liq_price))
            elif sl_hit:
                hits.append(self._close(pid, "STOP_LOSS", p.sl))
            elif tp_hit:
                hits.append(self._close(pid, "TAKE_PROFIT", p.tp))
            else:
                p.unrealized = (close - p.entry) * p.qty * (1 if long else -1)
        return hits

    def _close(self, pid: str, cause: str, px: float) -> dict:
        p = self.positions.pop(pid, None)
        if not p:
            return {}
        long = p.side == "BUY"
        gross = (px - p.entry) * p.qty * (1 if long else -1)
        fees = p.qty * px * self.taker_fee
        net = gross - fees
        # ISOLATED margin caps the loss at the margin posted. Without this clamp a liquidation
        # could report a loss LARGER than the account balance, which is exactly the arithmetic
        # the exchange prevents (docs errors 30002 / 30003).
        realised = max(net, -p.margin)
        self.balance += p.margin + realised
        self.balance = max(self.balance, 0.0)
        row = {"positionId": pid, "symbol": p.symbol, "side": p.side, "qty": p.qty,
               "entry": p.entry, "exit": px, "cause": cause, "gross": gross, "fees": fees,
               "realized_pnl": realised, "uncapped_pnl": net,
               "balance_after": self.balance, "leverage": p.leverage,
               "margin_capped": realised != net}
        self.closed.append(row)
        return row

    # -------------------------------------------------------- stats / reporting
    def stats(self) -> dict:
        n = len(self.closed)
        wins = sum(1 for c in self.closed if c["realized_pnl"] > 0)
        losses = sum(1 for c in self.closed if c["realized_pnl"] < 0)
        liq = sum(1 for c in self.closed if c["cause"] == "LIQUIDATION")
        gp = sum(c["realized_pnl"] for c in self.closed)
        return {"trades": n, "wins": wins, "losses": losses, "liquidations": liq,
                "win_rate": (wins / n) if n else 0.0, "gross_pnl": gp,
                "start_balance": self.start_balance, "end_balance": self.balance,
                "by_cause": {k: sum(1 for c in self.closed if c["cause"] == k)
                             for k in ("TAKE_PROFIT", "STOP_LOSS", "LIQUIDATION", "MANUAL")}}

    # no-ops the live client has, so Agent code paths stay identical
    def ping(self) -> bool:
        return True

    def server_time_ms(self) -> int:
        return int(time.time() * 1000)


# ============================================================ paper / backtest drivers
FIXDIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")

# Built-in universe used when fixtures/ is absent. Field names and value shapes are exactly
# what the live /api/v1/futures/market/trading_pairs response returns (see VERIFICATION.md).
OFFLINE_SPECS = [
    {"symbol": "BTCUSDT", "base": "BTC", "quote": "USDT", "minTradeVolume": "0.0001",
     "basePrecision": 4, "quotePrecision": 1, "maxLeverage": 100, "minLeverage": 1,
     "maxMarketOrderVolume": "50000", "symbolStatus": "OPEN", "isApiSupported": True,
     "priceProtectScope": "0.01", "_seed_price": 46000.0, "_quote_vol": 9_000_000_000},
    {"symbol": "ETHUSDT", "base": "ETH", "quote": "USDT", "minTradeVolume": "0.001",
     "basePrecision": 3, "quotePrecision": 2, "maxLeverage": 100, "minLeverage": 1,
     "maxMarketOrderVolume": "50000", "symbolStatus": "OPEN", "isApiSupported": True,
     "priceProtectScope": "0.01", "_seed_price": 1530.0, "_quote_vol": 4_000_000_000},
    {"symbol": "SOLUSDT", "base": "SOL", "quote": "USDT", "minTradeVolume": "0.01",
     "basePrecision": 2, "quotePrecision": 2, "maxLeverage": 50, "minLeverage": 1,
     "maxMarketOrderVolume": "50000", "symbolStatus": "OPEN", "isApiSupported": True,
     "priceProtectScope": "0.02", "_seed_price": 68.0, "_quote_vol": 1_500_000_000},
    {"symbol": "XRPUSDT", "base": "XRP", "quote": "USDT", "minTradeVolume": "1",
     "basePrecision": 0, "quotePrecision": 4, "maxLeverage": 50, "minLeverage": 1,
     "maxMarketOrderVolume": "5000000", "symbolStatus": "OPEN", "isApiSupported": True,
     "priceProtectScope": "0.02", "_seed_price": 0.55, "_quote_vol": 900_000_000},
    {"symbol": "DOGEUSDT", "base": "DOGE", "quote": "USDT", "minTradeVolume": "1",
     "basePrecision": 0, "quotePrecision": 5, "maxLeverage": 50, "minLeverage": 1,
     "maxMarketOrderVolume": "50000000", "symbolStatus": "OPEN", "isApiSupported": True,
     "priceProtectScope": "0.02", "_seed_price": 0.012, "_quote_vol": 700_000_000},
    # a deliberately tiny-minimum contract so the low-minimum scanner has something to keep
    {"symbol": "MICROUSDT", "base": "MICRO", "quote": "USDT", "minTradeVolume": "1",
     "basePrecision": 0, "quotePrecision": 6, "maxLeverage": 10, "minLeverage": 1,
     "maxMarketOrderVolume": "1000000", "symbolStatus": "OPEN", "isApiSupported": True,
     "priceProtectScope": "0.02", "_seed_price": 0.0004, "_quote_vol": 8_000_000},
    {"symbol": "DELISTEDUSDT", "base": "DL", "quote": "USDT", "minTradeVolume": "0.001",
     "basePrecision": 3, "quotePrecision": 4, "maxLeverage": 20, "minLeverage": 1,
     "symbolStatus": "STOP", "isApiSupported": False, "_seed_price": 0.5, "_quote_vol": 100},
]
OFFLINE_MMR = {"BTCUSDT": 0.004, "ETHUSDT": 0.005, "SOLUSDT": 0.01, "XRPUSDT": 0.01,
               "DOGEUSDT": 0.01, "MICROUSDT": 0.015}


def load_specs() -> list[dict]:
    path = os.path.join(FIXDIR, "trading_pairs.json")
    if not os.path.exists(path):
        log.warning("no fixtures/trading_pairs.json — using built-in offline universe")
        return list(OFFLINE_SPECS)
    rows = json.load(open(path))
    tpath = os.path.join(FIXDIR, "tickers.json")
    ticks = json.load(open(tpath)) if os.path.exists(tpath) else {}
    for r in rows:
        r.setdefault("minLeverage", 1)
        r.setdefault("isApiSupported", True)
        r.setdefault("symbolStatus", "OPEN")
        t = ticks.get(r["symbol"], {})
        r["_seed_price"] = to_float(t.get("lastPrice"), 1.0) or 1.0
        r["_quote_vol"] = to_float(t.get("quoteVol"), 1e6)
    log.info("loaded %d contracts from fixtures/trading_pairs.json", len(rows))
    return rows


def load_fixture_kline(symbol: str, interval: str) -> list[dict]:
    path = os.path.join(FIXDIR, f"kline_{symbol}_{interval}.json")
    return json.load(open(path)) if os.path.exists(path) else []


def load_fixture_tiers(symbol: str) -> list[dict]:
    path = os.path.join(FIXDIR, f"tiers_{symbol}.json")
    if os.path.exists(path):
        return json.load(open(path))
    return [{"symbol": symbol, "level": 1, "startValue": "0", "endValue": "1000000",
             "leverage": 50, "maintenanceMarginRate": f"{OFFLINE_MMR.get(symbol, 0.01):.6f}"}]


def build_paper_stack(cfg: Config, balance: float, seed: int = 7):
    """Scanner/Strategy/Executor wired to FakeRest — identical code path to live.

    DRY_RUN is forced OFF here on purpose: the transport is an in-process simulation, so a
    signed-preview-only run would never produce fills and the entry -> TP/SL -> exit path
    could not be observed. No live HTTP client is ever constructed by this function.
    """
    if cfg.dry_run:
        log.info("paper: DRY_RUN turned OFF (exchange is simulated in-process; nothing can "
                 "reach fapi.bitunix.com from this code path)")
        cfg.dry_run = False
    specs = load_specs()
    rest = FakeRest(cfg, specs, balance=balance, seed=seed)
    for s in specs:
        sym = s["symbol"]
        rest.tiers[sym] = load_fixture_tiers(sym)
        for iv in (cfg.ltf_interval, cfg.htf_interval):
            real = load_fixture_kline(sym, iv)
            if real:
                rest.set_series(sym, iv, real)
    scanner = SymbolScanner(rest, cfg)
    strategy = Strategy(cfg)
    tele = Telemetry(cfg.telemetry_path)
    executor = Executor(rest, cfg, scanner, tele)
    return rest, scanner, strategy, executor, tele


def _step_positions(rest: FakeRest, tele: Telemetry, cfg: Config, sym: str, bar: dict) -> None:
    hits = rest.advance(sym, to_float(bar["high"]), to_float(bar["low"]), to_float(bar["close"]))
    for h in hits:
        tele.record("EXIT", symbol=h["symbol"], side=h["side"], qty=h["qty"],
                    realized_pnl=h["realized_pnl"], cause=h["cause"], entry=h["entry"],
                    exit=h["exit"], balance_after=h["balance_after"], source="paper")
        log.info("  EXIT %s %s cause=%-12s pnl=%+.8f  balance=%.8f",
                 h["symbol"], h["side"], h["cause"], h["realized_pnl"], h["balance_after"])




def _set_clock(rest: FakeRest, cfg: Config) -> None:
    """Record which base interval drives the replay clock (BAR_MS lookup)."""
    rest._ltf = cfg.ltf_interval


def _reveal(rest: FakeRest, spec, bar: dict) -> None:
    """Make `bar` the newest CLOSED candle visible to the strategy for this symbol."""
    rest.set_asof(spec.symbol, _t(bar) + BAR_MS.get(rest._ltf, 300_000))
    rest.prices[spec.symbol] = to_float(bar["close"])


def _prepare(rest: FakeRest, cfg: Config, specs) -> dict:
    rest._ltf = cfg.ltf_interval
    out = {}
    for s in specs:
        out[s.symbol] = rest.series(s.symbol, cfg.ltf_interval)
    return out


def run(cfg: Config, balance_override: Optional[float] = None, cycles: int = 40,
        start_balance: float = 0.09) -> int:
    """Reveals one closed 5m candle per cycle and runs the real scanner/strategy/executor."""
    bal = balance_override if balance_override is not None else start_balance
    print(f"\n### PAPER MODE — fake exchange, starting balance {bal} {cfg.margin_coin}")
    print("### No API keys are read, and no order can leave this process.\n")
    rest, scanner, strategy, executor, tele = build_paper_stack(cfg, bal)
    _set_clock(rest, cfg)
    report = scanner.scan(bal)
    print_startup_report(report, cfg)
    if not report.candidates:
        print("\nNo contract minimum is reachable at this balance.")
        print("Raise --balance, or run `python fetch_fixtures.py` to scan the real 800+ set.")
        return 0

    specs = [c.spec for c in report.candidates]
    tape = _prepare(rest, cfg, specs)
    warm = cfg.ema_slow + cfg.reclaim_lookback + 8
    usable = min(len(v) for v in tape.values()) - warm - 1
    steps = max(1, min(int(cycles), usable))
    if usable <= 0:
        print("Not enough candle history in the fixtures to warm up the indicators "
              f"(need {warm} bars, have {min(len(v) for v in tape.values())}).")
        return 0
    print(f"\n--- {steps} paper cycles, one closed {cfg.ltf_interval} candle each ---")
    ri = 0
    for k in range(steps):
        b = warm + k
        for spec in specs:
            _reveal(rest, spec, tape[spec.symbol][b])

        open_pos = rest.pending_positions()
        if open_pos:
            sym = open_pos[0]["symbol"]
            bar = tape[sym][b]
            hits = rest.advance(sym, to_float(bar["high"]), to_float(bar["low"]),
                                to_float(bar["close"]))
            for h in hits:
                tele.record("EXIT", symbol=h["symbol"], side=h["side"], qty=h["qty"],
                            realized_pnl=h["realized_pnl"], cause=h["cause"],
                            entry=h["entry"], exit=h["exit"],
                            balance_after=h["balance_after"], source="paper")
                log.info("  EXIT %s %s cause=%-12s pnl=%+.8f  balance=%.8f",
                         h["symbol"], h["side"], h["cause"], h["realized_pnl"],
                         h["balance_after"])
            log.info("cycle %02d  holding %s (%d open)", k + 1, sym, len(open_pos))
            continue

        spec = specs[ri % len(specs)]
        ri += 1
        bar = tape[spec.symbol][b]
        htf = rest.kline(spec.symbol, cfg.htf_interval, cfg.kline_limit)
        ltf = rest.kline(spec.symbol, cfg.ltf_interval, cfg.kline_limit)
        depth = rest.depth(spec.symbol, "5")
        qty = executor.size_order(spec.symbol, rest.balance, spec.effective_leverage,
                                  price=rest.prices[spec.symbol])
        d = strategy.evaluate(spec, htf, ltf, depth, qty or 0.0)
        log.info("cycle %02d  %s", k + 1, d.summary())
        if cfg.verbose and not d.tradable:
            print(explain(d))
        if d.tradable:
            res = executor.open_entry(d, rest.balance)
            log.info("  ENTRY -> %s", res.show())
    _print_results(rest, tele, cfg, label="PAPER")
    return 0


def backtest(cfg: Config, balance_override: Optional[float] = None, walk: int = 150) -> int:
    """Per-contract replay of REAL fixture candles, resolving TP/SL/liq bar by bar."""
    bal = balance_override if balance_override is not None else start_default(cfg)
    rest, scanner, strategy, executor, tele = build_paper_stack(cfg, bal)
    _set_clock(rest, cfg)
    report = scanner.scan(bal)
    print_startup_report(report, cfg)
    if not report.candidates:
        print("nothing eligible at this balance")
        return 0
    first_fail: dict[str, int] = {}
    signals = filled = 0
    print(f"\n--- backtest: replaying up to {walk} candles per eligible contract ---")
    for cand in report.candidates[:10]:
        spec = cand.spec
        ltf_all = load_fixture_kline(spec.symbol, cfg.ltf_interval) or rest.series(
            spec.symbol, cfg.ltf_interval)
        htf_all = load_fixture_kline(spec.symbol, cfg.htf_interval) or rest.series(
            spec.symbol, cfg.htf_interval)
        rest.set_series(spec.symbol, cfg.ltf_interval, ltf_all)
        rest.set_series(spec.symbol, cfg.htf_interval, htf_all)
        warm = cfg.ema_slow + cfg.reclaim_lookback + 8
        if len(ltf_all) < warm + 3:
            log.info("%s: fixture history too short (%d bars) — run fetch_fixtures.py",
                     spec.symbol, len(ltf_all))
            continue
        n = min(len(ltf_all), len(htf_all), warm + walk)
        for i in range(warm, n):
            _reveal(rest, spec, ltf_all[i])
            depth = rest.depth(spec.symbol, "5")
            qty = executor.size_order(spec.symbol, rest.balance, spec.effective_leverage,
                                  price=rest.prices[spec.symbol])
            d = strategy.evaluate(spec,
                                  rest.kline(spec.symbol, cfg.htf_interval, cfg.kline_limit),
                                  rest.kline(spec.symbol, cfg.ltf_interval, cfg.kline_limit),
                                  depth, qty or 0.0)
            if not d.tradable:
                for g in d.gates:
                    if not g.passed:
                        first_fail[g.name] = first_fail.get(g.name, 0) + 1
                        break
                continue
            signals += 1
            log.info("%s bar%4d SIGNAL %s", spec.symbol, i, d.summary())
            res = executor.open_entry(d, rest.balance)
            if not res.ok:
                log.info("   entry refused: %s", res.reason)
                continue
            filled += 1
            for bar in ltf_all[i + 1:]:
                hits = rest.advance(spec.symbol, to_float(bar["high"]), to_float(bar["low"]),
                                    to_float(bar["close"]))
                if hits:
                    for h in hits:
                        tele.record("EXIT", symbol=h["symbol"], side=h["side"], qty=h["qty"],
                                    realized_pnl=h["realized_pnl"], cause=h["cause"],
                                    entry=h["entry"], exit=h["exit"], source="backtest",
                                    balance_after=h["balance_after"])
                        log.info("   EXIT cause=%-12s pnl=%+.8f balance=%.8f",
                                 h["cause"], h["realized_pnl"], h["balance_after"])
                    break
            break   # one concurrent position — the single-position rule
    print("\n" + "=" * 74)
    print(f"BACKTEST  balance {bal} {cfg.margin_coin} · eligible {len(report.candidates)} · "
          f"signals {signals} · filled {filled}")
    print("  first-failing gate tally:")
    for k, v in sorted(first_fail.items(), key=lambda kv: -kv[1]):
        print(f"    {k:<22} {v}")
    _print_results(rest, tele, cfg, label="BACKTEST")
    return 0


def start_default(cfg: Config) -> float:
    return 0.09


def _print_results(rest: FakeRest, tele: Telemetry, cfg: Config, label: str) -> None:
    st = rest.stats()
    print("\n" + "=" * 74)
    print(f"{label} RESULTS")
    print("=" * 74)
    print(f"  trades        : {st['trades']}  (wins {st['wins']} / losses {st['losses']})")
    print(f"  win rate      : {st['win_rate']:.1%}")
    print(f"  liquidations  : {st['liquidations']}   <- the max-leverage isolated risk")
    print(f"  gross pnl     : {st['gross_pnl']:+.8f} {cfg.margin_coin}")
    print(f"  balance       : {st['start_balance']} -> {st['end_balance']:.8f}")
    print(f"  exits by cause: {st['by_cause']}")
    print(f"  REST calls    : place_order={rest.calls['place_order']} "
          f"change_margin_mode={rest.calls['change_margin_mode']} "
          f"change_leverage={rest.calls['change_leverage']}")
    print("=" * 74)
    tele.print_rollup()
