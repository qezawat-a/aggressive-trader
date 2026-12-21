"""Dynamic low-minimum symbol scanner (REST).

Goal: with a micro balance (think 0.9, or even 0.09 USDT) find every contract whose
exchange minimum is actually reachable at that symbol's own verified max leverage.

All arithmetic uses ONLY fields that the live `/api/v1/futures/market/trading_pairs`
response really contains:
    minTradeVolume  string  minimum opening amount in BASE coin
    basePrecision   int     decimals for qty   -> qty step  = 10**-basePrecision
    quotePrecision  int     decimals for price  -> px  tick = 10**-quotePrecision
    maxLeverage     int
    symbolStatus    OPEN | CANCEL_ONLY | STOP
    isApiSupported  bool

There is NO tickSize/stepSize field on Bitunix — do not look for one.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Optional

from bitunix_rest import BitunixError, to_float
from config import Config

log = logging.getLogger("bitunix.scanner")


# ------------------------------------------------------------------ primitives
def step_from_precision(precision: int) -> str:
    """10**-precision as a decimal string (4 -> "0.0001", 0 -> "1")."""
    p = max(0, int(precision))
    return "1" if p == 0 else f"{10 ** -p:.{p}f}"


def floor_to_step(value: float, precision: int) -> float:
    """truncate DOWN to `precision` decimals — never round up past affordable balance."""
    p = max(0, int(precision))
    factor = 10 ** p
    return int(value * factor + 1e-9) / factor


def dec(value: float, precision: int) -> str:
    """Format a float as a fixed-decimal string, trailing zeros kept (API wants strings)."""
    p = max(0, int(precision))
    return f"{value:.{p}f}"


# ----------------------------------------------------------------------- records
@dataclass
class SymbolSpec:
    symbol: str
    base: str
    quote: str
    min_trade_volume: float
    base_precision: int
    quote_precision: int
    max_leverage: int
    min_leverage: int
    symbol_status: str
    api_supported: bool
    max_market_order_volume: float = 0.0
    price_protect_scope: float = 0.0
    last_price: float = 0.0
    mark_price: float = 0.0
    quote_vol_24h: float = 0.0
    maint_margin_rate: float = 0.0          # from position tiers, level matching our notional
    tier_level: int = 0
    tier_table: list = field(default_factory=list)   # raw get_position_tiers rows
    leverage_cap: int = 0                   # 0 = use the verified maxLeverage
    applied_leverage: int = 0               # what change_leverage/get_leverage_margin_mode
                                            # actually reports back; 0 = never verified

    # --- derived -----------------------------------------------------------
    @property
    def leverage(self) -> int:
        """Effective leverage: the contract's verified maxLeverage, optionally capped.

        Capping widens the isolated liquidation distance, which is what lets a stop that also
        clears 5m candle noise fit. It is a tuning knob, NOT a precondition for trading.
        0 = no cap.
        """
        if self.leverage_cap and self.leverage_cap < self.max_leverage:
            return max(1, int(self.leverage_cap))
        return int(self.max_leverage)

    @property
    def effective_leverage(self) -> int:
        """The leverage to do RISK MATHS with.

        Prefer the value the exchange actually applied (read back after change_leverage).
        Bitunix caps leverage by position tier, so a request for maxLeverage on a size that
        falls outside tier 1 is answered with a LOWER leverage — and liquidation therefore
        happens sooner than maxLeverage arithmetic suggests.
        """
        return int(self.applied_leverage or self.leverage)

    @property
    def qty_step(self) -> float:
        return 10 ** -self.base_precision

    @property
    def price_tick(self) -> float:
        return 10 ** -self.quote_precision

    @property
    def min_order_notional(self) -> float:
        """Exchange minimum expressed in quote ccy at the current price."""
        return self.min_trade_volume * (self.last_price or self.mark_price)

    def tier_leverage_ceiling(self, notional: float) -> int:
        """Leverage ceiling the position would actually land in at `notional` quote USDT.

        Returns 0 when no tier data was loaded (caller then keeps its current assumption).
        """
        if not self.tier_table:
            return 0
        for t in self.tier_table:
            lo, hi = to_float(t.get("startValue")), to_float(t.get("endValue"))
            if lo <= notional and (hi <= 0 or notional <= hi):
                return int(to_float(t.get("leverage"), 0))
        return int(to_float(self.tier_table[-1].get("leverage"), 0))

    def liquidation_distance_pct(self, margin_mode: str = "ISOLATION",
                                 equity: float = 0.0, notional: float = 0.0) -> float:
        """LONG distance to liquidation as a fraction of entry price.

        ISOLATION (docs/liquidation-mechanism): liq = entry x (1 - 1/L + mmr)
            -> distance = 1/L - mmr              only the slice of margin is at risk
        CROSS: the whole account equity backs the position
            -> distance = equity / notional - mmr
           With a small position against a big balance this is enormous, which is why a wide
           stop that is impossible under ISOLATION at 200x is trivially fine under CROSS.
           (It collapses back toward the isolated number when the position swallows the
           balance, i.e. full-balance sizing.)
        """
        lev = self.effective_leverage
        mmr = self.maint_margin_rate
        if str(margin_mode).upper() == "CROSS":
            if notional > 0 and equity > 0:
                return max(0.0, (equity / notional) - mmr)
            # no equity/notional supplied -> fall back to the isolated reading
        if lev <= 0:
            return 0.0
        return max(0.0, (1.0 / lev) - mmr)


@dataclass
class Candidate:
    spec: SymbolSpec
    available_balance: float
    leverage: int
    affordable_notional: float
    order_qty: float
    order_notional: float
    liquidation_distance_pct: float

    @property
    def qty_at_minimum(self) -> bool:
        return abs(self.order_qty - self.spec.min_trade_volume) < 1e-12


@dataclass
class ScanReport:
    balance: float
    specs_loaded: int
    open_usdt: int
    candidates: list = field(default_factory=list)
    rejected: dict = field(default_factory=dict)      # reason -> count
    examples: list = field(default_factory=list)      # (symbol, reason) for the top rejects
    tier_failures: int = 0


REASONS = (
    "status_not_open", "api_disabled", "non_usdt_quote", "no_price", "zero_leverage",
    "notional_below_minimum", "qty_below_minTradeVolume", "no_margin_budget",
    "liq_distance_too_tight",
)


class SymbolScanner:
    """`rest` is duck-typed: the live BitunixRest or paper.FakeRest, same method names."""

    def __init__(self, rest, cfg: Config):
        self.rest = rest
        self.cfg = cfg
        self.specs: dict[str, SymbolSpec] = {}

    # ---------------------------------------------------------- live balance
    def fetch_usdt_available(self) -> float:
        """GET /api/v1/futures/account?marginCoin=USDT  (data is LIST).

        Tiny balances are legitimate: 0.9 USDT must pass through untouched. Without API
        keys (pure discovery / paper mode) we cannot sign, so 0.0 is returned and the
        caller decides whether that is fatal.
        """
        try:
            rows = self.rest.single_account(self.cfg.margin_coin)
        except BitunixError as exc:
            if exc.code in (10003, 401):
                log.warning("no usable API credentials — balance discovery skipped (%s)", exc.code)
                return 0.0
            raise
        if not rows:
            return 0.0
        row = rows[0] if isinstance(rows, list) else rows
        return to_float(row.get("available"))

    # ------------------------------------------------------------- discovery
    def load_specs(self) -> list[SymbolSpec]:
        """trading_pairs + tickers in two signed-free calls, joined in memory."""
        pairs = self.rest.trading_pairs()
        log.info("trading_pairs returned %d contracts", len(pairs))
        tickers = self.rest.tickers()
        px = {t.get("symbol"): t for t in tickers}

        out: list[SymbolSpec] = []
        for p in pairs:
            sym = p.get("symbol")
            if not sym:
                continue
            t = px.get(sym, {})
            spec = SymbolSpec(
                symbol=sym,
                base=str(p.get("base", "")),
                quote=str(p.get("quote", "")),
                min_trade_volume=to_float(p.get("minTradeVolume")),
                base_precision=int(to_float(p.get("basePrecision"), 0)),
                quote_precision=int(to_float(p.get("quotePrecision"), 0)),
                max_leverage=int(to_float(p.get("maxLeverage"), 0)),
                min_leverage=int(to_float(p.get("minLeverage"), 1)),
                symbol_status=str(p.get("symbolStatus", "")),
                api_supported=bool(p.get("isApiSupported", False)),
                max_market_order_volume=to_float(p.get("maxMarketOrderVolume")),
                price_protect_scope=to_float(p.get("priceProtectScope")),
                last_price=to_float(t.get("lastPrice")),
                mark_price=to_float(t.get("markPrice")),
                quote_vol_24h=to_float(t.get("quoteVol")),
                leverage_cap=int(getattr(self.cfg, "leverage_cap", 0) or 0),
            )
            self.specs[sym] = spec
            out.append(spec)
        return out

    def _attach_tier_mmr(self, specs: list[SymbolSpec]) -> int:
        """Position tiers are only worth fetching for the shortlist (10 req/sec/IP)."""
        failures = 0
        for s in specs:
            try:
                tiers = self.rest.position_tiers(s.symbol)
            except Exception as exc:   # noqa: BLE001
                failures += 1
                log.debug("tiers failed %s: %s", s.symbol, exc)
                continue
            # pick the tier whose [startValue,endValue) window holds our max affordable notional
            probe = s.min_order_notional or 1.0
            chosen = None
            for tier in tiers:
                lo, hi = to_float(tier.get("startValue")), to_float(tier.get("endValue"))
                if lo <= probe <= (hi if hi > 0 else float("inf")):
                    chosen = tier
                    break
            if chosen is None and tiers:
                chosen = tiers[0]
            s.tier_table = list(tiers)
            if chosen:
                s.maint_margin_rate = to_float(chosen.get("maintenanceMarginRate"))
                s.tier_level = int(to_float(chosen.get("level"), 1))
        # NOTE on tiers: the leverage CEILING falls as position notional grows through the
        # tier table. Sizing at tier-1 maxLeverage can therefore land the position in a
        # higher tier whose lower ceiling moves liquidation CLOSER than the strategy assumed.
        # executor.open_entry re-reads the applied leverage after change_leverage to catch it.
        return failures

    # ---------------------------------------------------------------- scan
    def scan(self, balance: Optional[float] = None) -> ScanReport:
        specs = self.load_specs()
        usable = [
            s for s in specs
            if s.symbol_status == "OPEN"                       # [doc] OPEN|CANCEL_ONLY|STOP
            and (s.quote or "USDT").upper() == "USDT"
            and (s.api_supported or not self.cfg.require_api_supported)
            and s.max_leverage > 0 and s.min_trade_volume > 0
            and s.last_price > 0
        ]
        usable.sort(key=lambda s: s.quote_vol_24h, reverse=True)
        focus = usable[: self.cfg.top_volume_focus]
        self._attach_tier_mmr(focus)

        bal = self.fetch_usdt_available() if balance is None else balance
        report = ScanReport(balance=bal, specs_loaded=len(specs), open_usdt=len(usable))
        if bal <= 0:
            report.rejected = {r: 0 for r in REASONS}
            report.rejected["no_margin_budget"] = len(focus)
            return report
        report.rejected = {r: 0 for r in REASONS}

        buf = self.cfg.trade_buffer
        for spec in focus:
            why = self._reject_reason(spec, bal, buf)
            if why:
                report.rejected[why] += 1
                if len(report.examples) < 12:
                    report.examples.append((spec.symbol, why))
                continue
            lev = spec.leverage
            notional = bal * buf * lev
            qty = floor_to_step(notional / spec.last_price, spec.base_precision)
            if qty < spec.min_trade_volume:
                report.rejected["qty_below_minTradeVolume"] += 1
                continue
            report.candidates.append(Candidate(
                spec=spec, available_balance=bal, leverage=lev,
                affordable_notional=notional, order_qty=qty,
                order_notional=qty * spec.last_price,
                liquidation_distance_pct=spec.liquidation_distance_pct(),
            ))

        # cheapest-entry symbols first, so the report reads "start here"
        report.candidates.sort(key=lambda c: c.spec.min_order_notional)
        return report

    def _reject_reason(self, s: SymbolSpec, bal: float, buf: float) -> Optional[str]:
        if s.symbol_status != "OPEN":
            return "status_not_open"
        if not s.api_supported and self.cfg.require_api_supported:
            return "api_disabled"
        if (s.quote or "USDT").upper() != "USDT":
            return "non_usdt_quote"
        if s.last_price <= 0:
            return "no_price"
        if s.max_leverage <= 0:
            return "zero_leverage"
        if bal * buf * s.max_leverage < s.min_order_notional:
            return "notional_below_minimum"
        return None

    def refresh_prices(self) -> int:
        """One tickers call keeps cached specs honest between poll cycles.

        Sizing and stop/target maths must use the current price, not the price from the
        startup scan — stale specs are how an order lands on the wrong side of the book.
        """
        try:
            rows = self.rest.tickers()
        except BitunixError as exc:
            log.warning("price refresh failed: %s", exc)
            return 0
        n = 0
        by_sym = {r.get("symbol"): r for r in rows}
        for sym, spec in self.specs.items():
            r = by_sym.get(sym)
            if not r:
                continue
            lp, mp = to_float(r.get("lastPrice")), to_float(r.get("markPrice"))
            if lp > 0:
                spec.last_price = lp
            if mp > 0:
                spec.mark_price = mp
            qv = to_float(r.get("quoteVol"))
            if qv:
                spec.quote_vol_24h = qv
            n += 1
        return n

    # ------------------------------------------------------------ order sizing
    def size_for(self, symbol: str, available_balance: float,
                 leverage: Optional[int] = None, price: Optional[float] = None,
                 mmr: Optional[float] = None) -> Optional[Candidate]:
        """Live sizing used by the executor: ~96% of *current* balance at max leverage,
        floored to the symbol's quantity step."""
        spec = self.specs.get(symbol)
        if spec is None:
            specs = self.load_specs()
            spec = next((x for x in specs if x.symbol == symbol), None)
        if spec is None:
            return None
        lev = int(leverage or spec.effective_leverage) or 1
        if mmr is not None:
            spec.maint_margin_rate = float(mmr)
        # `price` MUST be the price the order will actually execute against. Sizing off the
        # startup-scan price while the book has moved is how an order overshoots the margin
        # it can afford and comes back as error 20003 (insufficient balance).
        ref = float(price or spec.last_price or spec.mark_price or 0.0)
        if ref <= 0 or lev <= 0:
            return None
        if price is None and spec.last_price > 0:
            log.debug("%s sized off cached %.6g (no live price supplied) — pass "
                      "decision.entry_ref in trading paths", symbol, spec.last_price)
        notional = available_balance * self.cfg.trade_buffer * lev
        qty = floor_to_step(notional / ref, spec.base_precision)
        if qty < spec.min_trade_volume:
            return None
        return Candidate(
            spec=spec, available_balance=available_balance, leverage=lev,
            affordable_notional=notional, order_qty=qty, order_notional=qty * ref,
            liquidation_distance_pct=spec.liquidation_distance_pct(),
        )


# ------------------------------------------------------------------- the report
def print_startup_report(rep: ScanReport, cfg: Config) -> None:
    W = 96
    print("=" * W)
    print("BITUNIX Futures — LOW-MINIMUM SYMBOL SCAN")
    print("=" * W)
    print(f"  margin coin          : {cfg.margin_coin}")
    print(f"  available balance    : {rep.balance:.6f} {cfg.margin_coin}")
    print(f"  trade buffer         : {cfg.trade_buffer:.2%} of balance (rest = fee/buffer)")
    print(f"  contracts loaded     : {rep.specs_loaded}")
    print(f"  OPEN USDT + API ok   : {rep.open_usdt}")
    print("-" * W)
    if not rep.candidates:
        print("  NO symbol's minimum order is reachable with this balance. See rejects below.")
    else:
        print(f"{'#':<4}{'SYMBOL':<16}{'MAXLEV':>7}{'MIN QTY':>12}{'MIN NOTIONAL':>15}"
              f"{'ORDER QTY':>14}{'NOTIONAL':>13}{'LIQ DIST':>10}")
        print("-" * W)
        for i, c in enumerate(rep.candidates, 1):
            s = c.spec
            print(f"{i:<4}{s.symbol:<16}{c.leverage:>6}x{dec(s.min_trade_volume, s.base_precision):>12}"
                  f"{c.spec.min_order_notional:>15.4f}{dec(c.order_qty, s.base_precision):>14}"
                  f"{c.order_notional:>13.3f}{c.liquidation_distance_pct * 100:>9.2f}%")
        print("-" * W)
        exact = sum(1 for c in rep.candidates if c.qty_at_minimum)
        print(f"  {len(rep.candidates)} eligible symbol(s); {exact} sized at exactly minTradeVolume.")
    print("-" * W)
    print("  rejection tally:")
    for reason, n in sorted(rep.rejected.items(), key=lambda kv: -kv[1]):
        if n:
            print(f"    {reason:<28} {n}")
    if rep.examples:
        print("  sample rejects: " + ", ".join(f"{sym}({why})" for sym, why in rep.examples[:6]))
    if rep.candidates:
        tight = [c for c in rep.candidates if c.liquidation_distance_pct < 0.01]
        if tight:
            print(f"  note: {len(tight)}/{len(rep.candidates)} eligible symbols liquidate under 1.00% "
                  f"from entry at max leverage.")
            print("        Those are still TRADEABLE — the stop is clamped inside that distance.")
            print("        Consequence: stops sit close to the spread, so expect frequent stop-outs")
            print("        and fee bleed, not liquidation. Tune with SL_ATR_MULT / LIQ_SAFETY_FRACTION,")
            print("        or cap leverage with LEVERAGE_CAP for wider stops.")
    print("=" * W)
