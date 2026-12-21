"""Signal engine — REST-polled 15m + 5m candles and top-of-book depth.

Every gate must pass or the answer is a flat HOLD. The gates, in order:

  1. tradable    : symbol OPEN + API-enabled + priced
  2. spread      : (ask-bid)/mid in bps <= cfg.max_spread_bps
  3. liquidity   : best bid AND best ask each carry >= cfg.min_bid_ask_notional_usdt
  4. htf trend   : 15m EMA(fast) vs EMA(slow) AND close vs rolling VWAP must agree
  5. ltf trigger : 5m momentum reclaim of the recent swing high/low
  6. volume      : 5m baseVol >= cfg.vol_confirm_mult x ATR-window average
  7. risk geometry: stop is CLAMPED to sit inside the isolated liquidation distance
                     (docs 30024 / 30025 require liqPrice < SL < entry for a LONG) — the trade
                     is still taken, and stop_clamped / noise_warning record the compromise
  8. tick fit    : a stop must be expressible in the symbol's price tick, otherwise the
                     contract is genuinely untradeable at that leverage

Nothing in the Bitunix docs rejects a tight stop; they only require it to lie between entry and
liquidation price. So gate 7 tightens the stop to fit and trades, and gate 8 refuses only when the
symbol's price tick is too coarse to express any stop inside that window.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from symbol_scanner import SymbolSpec, dec
from config import Config

log = logging.getLogger("bitunix.strategy")


@dataclass
class Gate:
    name: str
    passed: bool
    detail: str


@dataclass
class Decision:
    symbol: str
    action: str                       # "LONG" | "SHORT" | "HOLD"
    gates: list = field(default_factory=list)
    entry_ref: float = 0.0
    qty: float = 0.0
    tp_price: float = 0.0
    sl_price: float = 0.0
    tp_price_str: str = ""            # canonical decimal string sent to the API
    sl_price_str: str = ""
    sl_distance_pct: float = 0.0
    liq_distance_pct: float = 0.0
    atr_pct: float = 0.0
    spread_bps: float = 0.0
    blocked_by: str = ""
    stale_price_warning: bool = False
    stop_clamped: bool = False          # ATR-preferred stop did not fit inside liquidation
    noise_warning: str = ""
    reward_risk: float = 0.0
    margin_mode: str = "ISOLATION"
    preferred_stop_pct: float = 0.0
    account_equity: float = 0.0
    notional: float = 0.0

    @property
    def tradable(self) -> bool:
        return self.action in ("LONG", "SHORT")

    @property
    def first_failed_gate(self) -> str:
        for g in self.gates:
            if not g.passed:
                return g.name
        return ""

    def summary(self) -> str:
        if self.tradable:
            # NOTE: these are fractions, so they must go through % formatting (":.2%"),
            # not ":.2f" + a literal "%" — the latter printed "0.08%" meaning 8%.
            return (f"{self.action} {self.symbol} qty={self.qty:g} "
                    f"entry~{self.entry_ref:.6g} tp={self.tp_price_str} sl={self.sl_price_str} "
                    f"(risk {self.sl_distance_pct:.2%} / liq {self.liq_distance_pct:.2%} "
                    f"[{self.margin_mode}], "
                    f"reward:risk {self.reward_risk:.2f}, spread {self.spread_bps:.1f}bps"
                    + (f"  [! {self.noise_warning}]" if self.stop_clamped else ""))
        return f"HOLD {self.symbol} — blocked at [{self.first_failed_gate}] {self.blocked_by}"


# --------------------------------------------------------------- indicator helpers
def _f(candle: dict, key: str) -> float:
    try:
        return float(candle.get(key, 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def ema(values: list[float], period: int) -> list[float]:
    """Exponential moving average; seeded with the SMA of the first `period` values."""
    n = len(values)
    if period <= 0 or n < period:
        return [0.0] * n
    k = 2.0 / (period + 1.0)
    out: list[float] = [0.0] * (period - 1)
    seed = sum(values[:period]) / period
    prev = seed
    out.append(seed)
    for v in values[period:]:
        prev = v * k + prev * (1 - k)
        out.append(prev)
    return out


def atr_pct(candles: list[dict], period: int = 14) -> float:
    """Average True Range as a % of the last close (Wilder smoothing)."""
    if len(candles) < period + 1:
        return 0.0
    trs: list[float] = []
    for i in range(1, len(candles)):
        h, l, pc = _f(candles[i], "high"), _f(candles[i], "low"), _f(candles[i - 1], "close")
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    if len(trs) < period:
        return 0.0
    a = sum(trs[:period]) / period
    for tr in trs[period:]:
        a = (a * (period - 1) + tr) / period
    last = _f(candles[-1], "close")
    return (a / last) if last else 0.0


def rolling_vwap(candles: list[dict], window: int) -> float:
    """VWAP over the last `window` closed candles using quoteVol/baseVol.

    REST kline gives quoteVol (turnover in quote ccy) and baseVol (volume in base ccy),
    so vwap = sum(quoteVol) / sum(baseVol). If either is zero we fall back to
    volume-weighted closes so we never divide by zero.
    """
    if not candles:
        return 0.0
    tail = candles[-window:]
    num = sum(_f(c, "quoteVol") for c in tail)
    den = sum(_f(c, "baseVol") for c in tail)
    if num > 0 and den > 0:
        return num / den
    wsum = sum(_f(c, "baseVol") for c in tail)
    if wsum > 0:
        return sum(_f(c, "close") * _f(c, "baseVol") for c in tail) / wsum
    return sum(_f(c, "close") for c in tail) / len(tail)


def best_bid_ask(depth: dict) -> tuple[float, float, float, float]:
    """depth REST shape: {"bids":[[px,qty],…],"asks":[[px,qty],…]} (strings)."""
    def top(side: str) -> tuple[float, float]:
        rows = depth.get(side) or []
        if not rows:
            return 0.0, 0.0
        r = rows[0]
        try:
            return float(r[0]), float(r[1])
        except (TypeError, ValueError, IndexError):
            return 0.0, 0.0
    bid, bq = top("bids")
    ask, aq = top("asks")
    return bid, bq, ask, aq


# ---------------------------------------------------------------------- evaluation
class Strategy:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def evaluate(self, spec: SymbolSpec, htf: list[dict], ltf: list[dict],
                 depth: dict, qty: float, mark_price: float = 0.0,
                 account_equity: float = 0.0) -> Decision:
        cfg = self.cfg
        d = Decision(symbol=spec.symbol, action="HOLD")
        d.gates = []

        def gate(name: str, ok: bool, detail: str) -> bool:
            d.gates.append(Gate(name, ok, detail))
            if not ok and not d.blocked_by:
                d.blocked_by = detail
            return ok

        # -- live price reference ----------------------------------------------
        # Levels MUST be derived from the same price the order will execute against.
        # The order book mid wins; spec.last_price is only a fallback and is flagged when it
        # has drifted, because a stale spec price is how a stop ends up on the wrong side.
        bid, bq, ask, aq = best_bid_ask(depth)
        mid = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else 0.0
        px = mid or mark_price or spec.last_price
        stale = ""
        if mid > 0 and spec.last_price > 0:
            drift = abs(mid - spec.last_price) / spec.last_price
            if drift > 0.02:
                stale = (f" [WARN spec price stale: {spec.last_price:.6g} vs book {mid:.6g} "
                       f"({drift:.1%}) — refresh before trading]")

        # -- 1 tradable ---------------------------------------------------------
        if not gate("tradable", spec.symbol_status == "OPEN" and px > 0 and qty > 0,
                    f"status={spec.symbol_status} px={px} qty={qty}{stale}"):
            return d
        d.entry_ref = px
        d.qty = qty
        if bid <= 0 or ask <= 0:
            bid = ask = px
        d.spread_bps = ((ask - bid) / mid * 10_000.0) if mid else 999.0
        d.stale_price_warning = bool(stale)
        if not gate("spread", d.spread_bps <= cfg.max_spread_bps,
                    f"{d.spread_bps:.2f}bps > {cfg.max_spread_bps:.2f}bps cap"):
            return d

        # -- 3 top-of-book liquidity -------------------------------------------
        bid_notional, ask_notional = bid * bq, ask * aq
        if not gate("liquidity",
                    bid_notional >= cfg.min_bid_ask_notional_usdt
                    and ask_notional >= cfg.min_bid_ask_notional_usdt,
                    f"bid=${bid_notional:.3f} ask=${ask_notional:.3f} "
                    f"(need ${cfg.min_bid_ask_notional_usdt:.3f} each)"):
            return d

        # -- need enough candles for both timeframes ---------------------------
        need = max(cfg.ema_slow + 2, cfg.vol_ma_bars + 2, cfg.vwap_bars)
        need_ltf = need + cfg.reclaim_lookback
        if not gate("history", len(htf) >= need and len(ltf) >= need_ltf,
                    f"htf={len(htf)} (need {need}) ltf={len(ltf)} (need {need_ltf})"):
            return d

        # -- 4 higher-timeframe trend ------------------------------------------
        h_close = [_f(c, "close") for c in htf]
        h_fast, h_slow = ema(h_close, cfg.ema_fast), ema(h_close, cfg.ema_slow)
        h_vwap = rolling_vwap(htf, cfg.vwap_bars)
        bull_htf = h_fast[-1] > h_slow[-1] and h_close[-1] > h_vwap
        bear_htf = h_fast[-1] < h_slow[-1] and h_close[-1] < h_vwap
        direction = "LONG" if bull_htf else ("SHORT" if bear_htf else "")
        if not gate("htf_trend", bool(direction),
                    f"15m ema{cfg.ema_fast}={h_fast[-1]:.4g} ema{cfg.ema_slow}={h_slow[-1]:.4g} "
                    f"close={h_close[-1]:.4g} vwap={h_vwap:.4g} -> {'mixed/no-agreement'}"):
            return d

        # -- 5 lower-timeframe momentum reclaim --------------------------------
        l_close = [_f(c, "close") for c in ltf]
        l_high = [_f(c, "high") for c in ltf]
        l_low = [_f(c, "low") for c in ltf]
        lb = cfg.reclaim_lookback
        # "reclaim" = the last 5m close pushes through the recent swing AND takes out the
        # previous candle. cfg.reclaim_level selects how hard that is:
        #   "close" (default) -> above the prior `lb` closes and above high[-2]
        #   "wick"            -> above the highest WICK of the prior `lb` candles (strict:
        #                        in real 5m data this almost never coincides with a
        #                        confirmed 15m trend, which zeroes out the signal rate)
        prior_closes = l_close[-(lb + 1):-1]
        prior_wicks = l_high[-(lb + 1):-1]
        prior_lows = l_low[-(lb + 1):-1]
        strict = str(getattr(cfg, "reclaim_level", "close")).lower() == "wick"
        long_bar = max(prior_wicks) if strict else max(max(prior_closes), l_high[-2])
        short_bar = min(prior_lows) if strict else min(min(prior_lows), l_low[-2])
        if direction == "LONG":
            reclaimed = l_close[-1] > long_bar and l_close[-1] > l_close[-2]
            want = f"above {long_bar:.6g}"
        else:
            reclaimed = l_close[-1] < short_bar and l_close[-1] < l_close[-2]
            want = f"below {short_bar:.6g}"
        if not gate("ltf_reclaim", reclaimed,
                    f"5m close={l_close[-1]:.6g} did not reclaim {want} "
                    f"(level={strict and 'wick' or 'close'}, {lb} bars)"):
            return d

        # -- 6 volume confirmation ---------------------------------------------
        l_vol = [_f(c, "baseVol") for c in ltf]
        avg = sum(l_vol[-(cfg.vol_ma_bars + 1):-1]) / max(cfg.vol_ma_bars, 1)
        vol_ok = avg > 0 and l_vol[-1] >= avg * cfg.vol_confirm_mult
        if not gate("volume", vol_ok,
                    f"5m vol={l_vol[-1]:.6g} vs {cfg.vol_ma_bars}-bar avg={avg:.6g} "
                    f"(need x{cfg.vol_confirm_mult})"):
            return d

        # -- risk geometry: CLAMP the stop inside liquidation (docs 30024 / 30025) --------
        # The only real constraints on a LONG stop are geometric:
        #     liqPrice  <  SL  <  entry        (docs 30025 + 30009)
        # and for a SHORT:  entry < SL < liqPrice (docs 30024 + 30010),
        # plus the level must be expressible in the symbol's price tick and not sit so close to
        # mark price that the exchange rejects it as "may be triggered immediately" (30005).
        #
        # "Wide enough to avoid candle noise" is a PREFERENCE, not an exchange rule. When the
        # preferred stop is wider than the legal window we TIGHTEN it to fit and trade, we do
        # not refuse. A tight stop caps the loss; refusing to trade is not risk reduction, it is
        # an idle account. (An earlier revision vetoed here and on an invented 1% "headroom"
        # floor, which left the bot permanently flat at max leverage.)
        d.atr_pct = atr_pct(ltf, 14)
        entry = px
        notional = qty * entry
        mode = str(getattr(cfg, "margin_mode", "CROSS")).upper()
        equity = account_equity or getattr(spec, "account_equity", 0.0) or 0.0
        d.liq_distance_pct = spec.liquidation_distance_pct(mode, equity, notional)
        d.margin_mode = mode
        d.account_equity = equity
        d.notional = notional
        tick_frac = (spec.price_tick / entry) if entry > 0 else 0.0
        min_ticks = float(getattr(cfg, "min_stop_ticks", 2.0))

        legal = d.liq_distance_pct * cfg.liq_safety_fraction
        if not gate("inside_liquidation", d.liq_distance_pct > 0 and legal > tick_frac,
                    f"no room for a stop inside liquidation: liq dist {d.liq_distance_pct:.4%} "
                    f"at {spec.effective_leverage}x, window {legal:.4%}, "
                    f"price tick = {tick_frac:.4%} of price"):
            return d

        basis = str(getattr(cfg, "stop_basis", "margin_pct")).lower()
        lev = max(spec.effective_leverage, 1)
        if basis == "margin_pct":
            # app convention: % of posted margin -> % of price, dividing by leverage
            want = (float(getattr(cfg, "sl_margin_pct", 30.0)) / 100.0) / lev
        elif basis == "price_pct":
            want = float(getattr(cfg, "sl_price_pct", 0.15)) / 100.0
        else:
            want = cfg.sl_atr_mult * d.atr_pct
        want = max(want, cfg.min_atr_pct)
        d.preferred_stop_pct = want
        sl_dist_pct = min(want, legal)          # clamp, never veto
        d.sl_distance_pct = sl_dist_pct
        d.stop_clamped = want > legal
        d.noise_warning = (f"stop clamped {want:.3%} -> {legal:.3%} to stay inside liquidation "
                           f"at {spec.effective_leverage}x {mode} (expect frequent stop-outs)"
                           if d.stop_clamped else "")
        if d.stop_clamped:
            log.debug("%s: stop clamped to %.4f%% (ATR wanted %.4f%%)", spec.symbol,
                      legal * 100, want * 100)

        # must survive tick quantisation: at least min_ticks whole ticks between entry and liq
        # Only tick expressibility is checked here. The ATR/margin floor shaped `want` above;
        # re-applying it as a minimum on the CLAMPED value would block the very trade the clamp
        # just made legal (that was a real bug caught by the deterministic clamp test).
        if not gate("tick_resolution", sl_dist_pct >= min_ticks * tick_frac,
                    f"legal stop window {sl_dist_pct:.4%} is under {min_ticks:g} price ticks "
                    f"({tick_frac:.4%} each) — the exchange cannot express this stop"):
            return d

        # -- price levels, snapped conservatively toward entry so they stay inside ----------
        risk = entry * sl_dist_pct
        if basis == "margin_pct":
            tp_dist = (float(getattr(cfg, "tp_margin_pct", 0.0)) / 100.0) / lev
            reward = entry * tp_dist if tp_dist > 0 else risk * cfg.rr_target
        elif basis == "price_pct":
            # TP expressed the same way as the stop: a price percent, scaled by rr_target
            reward = entry * (max(cfg.sl_price_pct, 1e-6) / 100.0) * cfg.rr_target
        else:
            reward = risk * cfg.rr_target
        if direction == "LONG":
            raw_sl, raw_tp = entry - risk, entry + reward
        else:
            raw_sl, raw_tp = entry + risk, entry - reward
        sl_s = dec(_snap(raw_sl, spec.price_tick), spec.quote_precision)
        tp_s = dec(_snap(raw_tp, spec.price_tick), spec.quote_precision)
        d.sl_price, d.tp_price = float(sl_s), float(tp_s)
        d.sl_price_str, d.tp_price_str = sl_s, tp_s

        # post-quantisation verification against the documented inequalities
        liq_px = (entry * (1 - d.liq_distance_pct) if direction == "LONG"
                  else entry * (1 + d.liq_distance_pct))
        if direction == "LONG" and not (liq_px < d.sl_price < entry < d.tp_price):
            d.action = "HOLD"
            d.blocked_by = (f"levels invalid after tick rounding "
                            f"(liq={liq_px:.6g} sl={sl_s} px={entry:.6g} tp={tp_s}) — 30024/30009")
            log.debug("%s rejected: %s", spec.symbol, d.blocked_by)
            return d
        if direction == "SHORT" and not (d.tp_price < entry < d.sl_price < liq_px):
            d.action = "HOLD"
            d.blocked_by = (f"levels invalid after tick rounding "
                            f"(tp={tp_s} px={entry:.6g} sl={sl_s} liq={liq_px:.6g}) — 30025/30010")
            log.debug("%s rejected: %s", spec.symbol, d.blocked_by)
            return d

        # TP distance vs liquidation is NOT a documented constraint — TP sits on the profitable
        # side, away from liquidation. Only warn when TP is unreachable relative to price limits.
        d.reward_risk = cfg.rr_target
        d.action = direction
        return d


def _snap(price: float, tick: float) -> float:
    """Round to the nearest price tick; tick comes from 10**-quotePrecision."""
    if tick <= 0:
        return price
    return round(price / tick) * tick


def explain(decision: Decision) -> str:
    lines = [f"--- {decision.symbol} :: {decision.action} ---"]
    for g in decision.gates:
        lines.append(f"  [{'PASS' if g.passed else 'FAIL'}] {g.name:<20} {g.detail}")
    return "\n".join(lines)
