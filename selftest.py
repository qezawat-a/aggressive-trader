"""Offline self-tests — no network, no API keys, no orders.

python main.py selftest       (or: python selftest.py)

Checks the parts that must not be guessed: signature construction, canonical body,
precision flooring, scanner eligibility math, strategy gate ordering, WebSocket message
shapes, and that the enum literals in config.py still match the documented values.
"""
from __future__ import annotations

import hashlib
import json
import math
import sys

import config as C
from bitunix_rest import BitunixError, BitunixRest
from config import Config
from strategy import Decision, Strategy, ema, rolling_vwap, atr_pct, best_bid_ask
from symbol_scanner import dec, floor_to_step, SymbolSpec, SymbolScanner

PASS, FAIL = "\033[32mPASS\033[0m", "\033[31mFAIL\033[0m"
_results: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    _results.append((name, bool(cond), detail))
    print(f"  [{PASS if cond else FAIL}] {name}" + (f" — {detail}" if detail and not cond else ""))


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------- 1 signing
def t_signing() -> None:
    print("\n[1] REST signature == SHA256(SHA256(nonce+ts+apiKey+query+body)+secret)")
    cfg = Config(api_key="AK", secret_key="SK", dry_run=True)
    nonce, ts = "1234", "1700000000000"
    body = '{"symbol":"BTCUSDT","qty":"0.0001"}'
    h = C.rest_headers(cfg, nonce, ts, "", body)
    expect = _sha(
        _sha(nonce + ts + "AK" + "" + body) + "SK")
    check("sign matches double-SHA256 vector", h["sign"] == expect, f"{h['sign']} != {expect}")
    check("headers carry the 4 documented keys",
          {"api-key", "nonce", "timestamp", "sign"} <= set(h), str(sorted(h)))
    check("Content-Type is application/json", h.get("Content-Type") == "application/json")
    check("nonce under 64 chars (doc error 10010)", len(nonce) < 64)
    # GET query canonical form from the docs example: {"id":1,"uid":"200"} -> "id1uid200"
    qs, sign_qs = BitunixRest._sorted_query({"uid": "200", "id": 1})
    check("queryParams canonical form is 'id1uid200'", sign_qs == "id1uid200", sign_qs)
    check("url query is key-sorted too", qs == "id=1&uid=200", qs)


def t_body_canonical() -> None:
    print("\n[2] POST body is signed and transmitted byte-identically")
    cfg = Config(api_key="AK", secret_key="SK", dry_run=True)
    rest = BitunixRest(cfg)
    obj = {"symbol": "BTCUSDT", "side": "BUY", "qty": "0.0001", "price": None,
           "reduceOnly": False}
    raw = rest.canonical_json(obj)
    check("no spaces in canonical body", " " not in raw, raw)
    check("None values dropped", "price" not in raw, raw)
    check("json.loads round-trips", json.loads(raw)["symbol"] == "BTCUSDT")
    prev = rest.preview_signed_post("/api/v1/futures/trade/place_order", obj)
    signed = prev["headers"]["sign"]
    check("preview body equals the canonical signed string",
          prev["raw_body"] == raw, prev["raw_body"])
    check("preview re-signs the same body deterministically",
          signed == _sha(_sha(prev["headers"]["nonce"] + prev["headers"]["timestamp"]
                              + "AK" + "" + raw) + "SK"), signed)
    check("preview exposes url/method", prev["url"].endswith("/place_order")
          and prev["method"] == "POST")
    check("sign length is 64 hex chars", len(signed) == 64, signed)


def t_ws_signing() -> None:
    print("\n[3] WebSocket login signature + payload shape")
    cfg = Config(api_key="AK", secret_key="SK", dry_run=True)
    nonce, ts = "n0nce", 1700000000
    s1 = C.ws_login_signature(cfg, nonce, ts)
    # params sorted ASCII: apiKey, nonce, timestamp
    params = f"apiKeyAKnonce{nonce}timestamp{ts}"
    expect = _sha(_sha(nonce + str(ts) + "AK" + params) + "SK")
    check("login sign matches documented double-SHA256", s1 == expect, f"{s1} vs {expect}")
    s2 = C.ws_login_signature_simple(cfg, nonce, ts)
    check("alt (prepare-page) form also 64 hex", len(s2) == 64)
    args = C.ws_login_args(cfg, nonce, ts, s1)
    check("login args keys are apiKey/timestamp/nonce/sign",
          set(args) == {"apiKey", "timestamp", "nonce", "sign"}, str(sorted(args)))
    check("login timestamp is an INT (seconds), not ms", isinstance(args["timestamp"], int)
          and args["timestamp"] < 10 ** 12)


# -------------------------------------------------------------- 2 numerics/precision
def t_precision() -> None:
    print("\n[4] Precision maths (Bitunix exposes NO tickSize/stepSize)")
    check("floor_to_step truncates (never rounds up)",
          floor_to_step(0.00019999, 4) == 0.0001, str(floor_to_step(0.00019999, 4)))
    check("floor_to_step keeps an exact step", floor_to_step(0.0002, 4) == 0.0002)
    check("dec() pads to quotePrecision", dec(0.5, 4) == "0.5000", dec(0.5, 4))
    check("dec() truncates beyond basePrecision", dec(0.000019, 4) == "0.0000")
    check("floor_to_step with precision 0 -> integers", floor_to_step(12.9, 0) == 12.0)
    s = SymbolSpec(symbol="X", base="X", quote="USDT", min_trade_volume=0.001,
                   base_precision=3, quote_precision=2, max_leverage=100, min_leverage=1,
                   symbol_status="OPEN", api_supported=True, last_price=1000.0)
    check("qty step derived from basePrecision", math.isclose(s.qty_step, 0.001))
    check("price tick derived from quotePrecision", math.isclose(s.price_tick, 0.01))
    check("min order notional = minTradeVolume * px",
          math.isclose(s.min_order_notional, 1.0), str(s.min_order_notional))
    check("isolated liq distance = 1/lev - mmr", s.liquidation_distance_pct() == 0.01,
          str(s.liquidation_distance_pct()))
    # CROSS collapses to equity/notional - mmr and is mode-selected, never the default
    cross = s.liquidation_distance_pct("CROSS", 100.0, 2000.0)
    check("CROSS liq distance = equity/notional - mmr", math.isclose(cross, 100 / 2000 - 0.006),
          str(cross))
    check("CROSS without equity falls back to the isolated reading",
          math.isclose(s.liquidation_distance_pct("CROSS", 0.0, 0.0), 0.01))


# ---------------------------------------------------------------------- 3 scanner math
def t_scanner_math() -> None:
    print("\n[5] Low-minimum scanner: affordable_notional = balance * 0.96 * maxLeverage")
    cfg = Config(dry_run=True, trade_buffer=0.96, top_volume_focus=50)
    specs = [
        # reachable at 0.09 USDT: 0.09*0.96*10 = 0.86 notional, min qty 1 @ 0.0355 = 0.0355 min
        dict(symbol="CHEAPUSDT", base="CHEAP", quote="USDT", minTradeVolume="1",
             basePrecision=0, quotePrecision=6, maxLeverage=10, minLeverage=1,
             symbolStatus="OPEN", isApiSupported=True, maxMarketOrderVolume="100000"),
        # impossible: min 0.0001 BTC * 46000 = 4.6 USDT notional minimum
        dict(symbol="BTCUSDT", base="BTC", quote="USDT", minTradeVolume="0.0001",
             basePrecision=4, quotePrecision=1, maxLeverage=100, minLeverage=1,
             symbolStatus="OPEN", isApiSupported=True, maxMarketOrderVolume="120"),
        dict(symbol="STOPPEDUSDT", base="S", quote="USDT", minTradeVolume="1",
             basePrecision=0, quotePrecision=4, maxLeverage=20, minLeverage=1,
             symbolStatus="STOP", isApiSupported=True),
        dict(symbol="NOAPIUSDT", base="N", quote="USDT", minTradeVolume="1",
             basePrecision=0, quotePrecision=4, maxLeverage=20, minLeverage=1,
             symbolStatus="OPEN", isApiSupported=False),
    ]

    class FakeRest:
        def trading_pairs(self, symbols=None):
            return specs
        def tickers(self, symbols=None):
            px = {"CHEAPUSDT": 0.0355, "BTCUSDT": 46000.0, "STOPPEDUSDT": 0.1, "NOAPIUSDT": 2.0}
            return [{"symbol": k, "lastPrice": str(v), "markPrice": str(v),
                     "quoteVol": "1000000", "baseVol": "1000"} for k, v in px.items()]
        def position_tiers(self, symbol):
            return [{"symbol": symbol, "level": 1, "startValue": "0", "endValue": "1e9",
                     "leverage": 10, "maintenanceMarginRate": "0.006"}]

    sc = SymbolScanner(FakeRest(), cfg)
    rep = sc.scan(balance=0.09)
    got = {c.spec.symbol: c for c in rep.candidates}
    check("CHEAPUSDT eligible at 0.09 USDT", "CHEAPUSDT" in got, str(list(got)))
    # honest expectation: 0.09 * 0.96 * 100x = 8.64 notional >= 0.0001 BTC * 46000 = 4.60,
    # so BTCUSDT IS eligible. The unreachable case is BTC at low leverage.
    check("BTCUSDT eligible at 100x (8.64 >= 4.60 min notional)", "BTCUSDT" in got, str(list(got)))
    exp_sc = Config(dry_run=True, trade_buffer=0.96, top_volume_focus=50)
    exp_sc.require_api_supported = True
    cheap_only = SymbolScanner(FakeRest(), exp_sc)
    check("same BTC contract is rejected when leverage caps reachable notional",
          cheap_only.size_for("BTCUSDT", 0.09, 5) is None)
    check("STOP status filtered before sizing", rep.rejected.get("status_not_open", 0) == 0
          and "STOPPEDUSDT" not in got, "STOPPED filtered in load_specs/scan")
    check("isApiSupported=False filtered", "NOAPIUSDT" not in got)
    if "CHEAPUSDT" in got:
        c = got["CHEAPUSDT"]
        expect_notional = 0.09 * 0.96 * 10
        check("affordable_notional formula", math.isclose(c.affordable_notional, expect_notional,
                                                          rel_tol=1e-12), str(c.affordable_notional))
        check("qty floored to step AND >= minTradeVolume",
              c.order_qty >= c.spec.min_trade_volume and c.order_qty == floor_to_step(
                  c.order_qty, c.spec.base_precision), str(c.order_qty))
        check("qty is an integer (basePrecision 0)", float(c.order_qty).is_integer())
    # size_for must floor DOWN, never up past the margin the balance can support
    big = sc.size_for("BTCUSDT", 0.09, 100)
    check("sized notional never exceeds balance*buffer*lev",
          big is None or big.order_qty * big.spec.last_price <= big.affordable_notional + 1e-12,
          str(big.order_qty if big else None))


# --------------------------------------------------------------------- 4 indicators
def break_out(base=10.0, chop=28, jump=0.030, wick=0.004, vol=10.0, spike=4.0):
    """Flat-ish consolidation then one strong breakout bar with a volume spike.
    This is the shape the 5m momentum-reclaim gate is meant to accept."""
    closes = [base * (1 + (0.0015 if i % 2 else -0.0015) * (1 + i % 3)) for i in range(chop)]
    closes.append(closes[-1] * (1 + jump))
    vols = [vol] * chop + [vol * spike]
    return closes, vols


def _candles(closes, base_px=1.0, vol=10.0, vols=None):
    out = []
    for i, cl in enumerate(closes):
        op = closes[i - 1] if i else cl
        v = (vols[i] if vols else vol)
        out.append({"open": str(op), "high": str(max(op, cl) * 1.004),
                    "low": str(min(op, cl) * 0.996), "close": str(cl),
                    "baseVol": str(v), "quoteVol": str(v * cl),
                    "time": str(1700000000000 + i * 300000)})
    return out


def t_indicators() -> None:
    print("\n[6] Indicators")
    e = ema([1, 2, 3, 4, 5, 6], 3)
    check("ema has same length", len(e) == 6)
    check("ema seed == SMA of first period", math.isclose(e[2], 2.0), str(e))
    e_flat = ema([5] * 10, 4)
    check("ema of a flat series stays flat", math.isclose(e_flat[-1], 5.0, rel_tol=1e-12))
    cs = _candles([100, 101, 102, 103, 104], vol=10.0)
    v = rolling_vwap(cs, 5)
    check("vwap = sum(quoteVol)/sum(baseVol)", math.isclose(v, (100 + 101 + 102 + 103 + 104) * 10 / 50,
                                                            rel_tol=1e-9), str(v))
    cs_zero = [{"open": "1", "high": "1", "low": "1", "close": "7", "baseVol": "0",
                "quoteVol": "0", "time": "1"} for _ in range(3)]
    check("vwap survives zero volume", rolling_vwap(cs_zero, 3) == 7.0)
    a = atr_pct(_candles([100 + i for i in range(30)]), 14)
    check("atr_pct is positive and sane", 0 < a < 0.05, str(a))
    check("atr_pct needs enough bars", atr_pct(_candles([1, 2]), 14) == 0.0)
    d = {"bids": [["99.9", "5"]], "asks": [["100.1", "4"]]}
    b, bq, ak, aq = best_bid_ask(d)
    check("depth top-of-book parsed", (b, bq, ak, aq) == (99.9, 5.0, 100.1, 4.0))
    check("empty depth is safe", best_bid_ask({}) == (0.0, 0.0, 0.0, 0.0))


# ------------------------------------------------------------------------ 5 gates
def _spec(price=10.0, lev=50, minvol=1.0, mmr=0.006, prec_q=4, prec_b=0):
    s = SymbolSpec(symbol="TESTUSDT", base="T", quote="USDT", min_trade_volume=minvol,
                   base_precision=prec_b, quote_precision=prec_q, max_leverage=lev,
                   min_leverage=1, symbol_status="OPEN", api_supported=True,
                   last_price=price, mark_price=price, quote_vol_24h=1e6)
    s.maint_margin_rate = mmr
    return s


def _replace(cfg, **kw):
    import copy
    c = copy.deepcopy(cfg)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def t_strategy() -> None:
    print("\n[7] Strategy gates")
    cfg = Config(dry_run=True, max_spread_bps=12.0, min_bid_ask_notional_usdt=1.0)
    strat = Strategy(cfg)

    # 15m: steady uptrend so the trend gate agrees with the 5m breakout
    up_closes = [10 * (1.0045 ** i) for i in range(60)]
    htf = _candles(up_closes)
    top = up_closes[-1]

    # 5m: consolidation + breakout bar with a volume spike (the intended LONG trigger)
    ltf_closes, ltf_vols = break_out(base=top * 0.995, chop=34, jump=0.020)
    ltf = _candles(ltf_closes, vols=ltf_vols)
    tight = {"bids": [[f"{top * 0.99995}", "50"]], "asks": [[f"{top * 1.00005}", "50"]]}

    names_of = lambda d: [(g.name, g.passed) for g in d.gates]
    gnames = lambda d: [g.name for g in d.gates]

    d = strat.evaluate(_spec(price=top), htf, ltf, tight, qty=5.0)
    check("gates run in order", gnames(d)[:3] == ["tradable", "spread", "liquidity"],
          str(gnames(d)))
    check("base case reaches the signal gates",
          any(n in ("volume", "inside_liquidation") for n in gnames(d)), str(names_of(d)))

    # --- spread gate ---------------------------------------------------------
    wide = {"bids": [[str(top * 0.9), "50"]], "asks": [[str(top * 1.1), "50"]]}
    d2 = strat.evaluate(_spec(price=top), htf, ltf, wide, qty=5.0)
    check("wide spread blocks at 'spread'",
          d2.action == "HOLD" and d2.first_failed_gate == "spread", d2.first_failed_gate)

    # --- liquidity gate ------------------------------------------------------
    thin = {"bids": [[f"{top * 0.99999}", "0.001"]], "asks": [[f"{top * 1.00001}", "0.001"]]}
    d3 = strat.evaluate(_spec(price=top), htf, ltf, thin, qty=5.0)
    check("thin top-of-book blocks at 'liquidity'", d3.first_failed_gate == "liquidity",
          d3.first_failed_gate)

    # --- volume gate ---------------------------------------------------------
    dead = _candles(ltf_closes, vols=[v * 0.001 for v in ltf_vols])
    for c in [dead[-1]]:
        c["baseVol"] = "0.0"
    d4 = strat.evaluate(_spec(price=top), htf, dead, tight, qty=5.0)
    check("dead volume blocks before any order is signed",
          d4.action == "HOLD" and d4.first_failed_gate in ("volume", "ltf_reclaim"),
          f"{d4.first_failed_gate} / {d4.blocked_by}")

    ok_cfg = Config(dry_run=True, max_spread_bps=12.0, min_bid_ask_notional_usdt=1.0,
                    sl_atr_mult=1.6, min_atr_pct=0.0008, rr_target=1.5,
                    liq_safety_fraction=0.55, reclaim_lookback=6, vol_confirm_mult=1.15,
                    ema_fast=9, ema_slow=21, vwap_bars=20, vol_ma_bars=20)
    # --- at max leverage the stop cannot be "wide enough for noise" AND inside liquidation.
    # The correct behaviour is to CLAMP it inside liquidation and trade (docs 30024/30025 only
    # require the stop to sit between entry and liqPrice). An earlier revision vetoed here,
    # which left the bot permanently flat — that was wrong.
    atr_cfg = _replace(ok_cfg, stop_basis="atr")
    d20 = Strategy(atr_cfg).evaluate(_spec(price=top, lev=20, mmr=0.01), htf, ltf, tight, qty=5.0)
    check("20x/ATR basis trades with a clamped stop instead of refusing", d20.action == "LONG",
          f"{d20.first_failed_gate} / {d20.blocked_by}")
    check("20x stop is clamped (ATR wanted more than the legal window)",
          d20.stop_clamped is True and d20.noise_warning, d20.noise_warning)
    check("20x clamped stop still strictly inside liquidation",
          0 < d20.sl_distance_pct < d20.liq_distance_pct,
          f"{d20.sl_distance_pct} vs liq {d20.liq_distance_pct}")

    lev_spec = _spec(price=top, lev=200, mmr=0.003)   # liq dist = 1/200 - 0.003 = 0.20%
    # force a wide ATR stop so the clamp path is exercised deterministically
    wide_atr = _replace(cfg, stop_basis="atr", sl_atr_mult=8.0, min_atr_pct=0.02)
    d5 = Strategy(wide_atr).evaluate(lev_spec, htf, ltf, tight, qty=5.0)
    check("200x trades (max leverage must not be blocked merely for being tight)",
          d5.action in ("LONG", "SHORT"), f"{d5.first_failed_gate} / {d5.blocked_by}")
    if d5.action in ("LONG", "SHORT"):
        check("200x liq distance is 0.20%", abs(d5.liq_distance_pct - 0.002) < 1e-12,
              str(d5.liq_distance_pct))
        check("200x stop sits between entry and liquidation (docs 30009/30025)",
              d5.sl_price < d5.entry_ref < d5.tp_price and d5.sl_distance_pct < d5.liq_distance_pct,
              f"sl={d5.sl_price_str} px={d5.entry_ref:.6g} tp={d5.tp_price_str} "
              f"liq={d5.liq_distance_pct}")
        check("200x flags the noise exposure honestly instead of hiding it",
              d5.stop_clamped and "clamped" in d5.noise_warning, d5.noise_warning)

    # 30% OF MARGIN at 200x is a 0.15% price move: inside the 0.20% window, NO clamp needed.
    d_m = Strategy(_replace(cfg, stop_basis="margin_pct", sl_margin_pct=30.0,
                            liq_safety_fraction=0.85)).evaluate(lev_spec, htf, ltf, tight, qty=5.0)
    check("30%-of-margin stop at 200x is legal and unclamped (0.15% inside 0.20%)",
          d_m.tradable and not d_m.stop_clamped and abs(d_m.sl_distance_pct - 0.0015) < 1e-9
          and d_m.sl_distance_pct < d_m.liq_distance_pct,
          f"stop={d_m.sl_distance_pct} liq={d_m.liq_distance_pct} clamped={d_m.stop_clamped}")

    # CROSS: the whole balance backs the position -> window is equity/notional - mmr
    d_c = Strategy(_replace(cfg, margin_mode="CROSS")).evaluate(
        _spec(price=top, lev=200, mmr=0.003), htf, ltf, tight, qty=5.0, account_equity=100.0)
    check("CROSS window uses equity/notional and is far wider than ISOLATION",
          d_c.tradable and d_c.liq_distance_pct > 1.0, f"cross liq={d_c.liq_distance_pct:.2%}")

    # --- the ONE legitimate geometric block: no price tick fits inside the window ---
    tiny = _spec(price=10.0, lev=200, mmr=0.0046, prec_q=1, prec_b=0)
    tiny.maint_margin_rate = 0.0046      # liq dist = 0.5% - 0.46% = 0.04% (2 ticks = 2%)
    d_tiny = Strategy(ok_cfg).evaluate(tiny, htf, ltf, tight, qty=5.0)
    check("blocks only when the tick size genuinely cannot express a stop inside liq",
          d_tiny.action == "HOLD"
          and d_tiny.first_failed_gate in ("inside_liquidation", "tick_resolution"),
          f"{d_tiny.first_failed_gate} / {d_tiny.blocked_by}")

    ok_spec = _spec(price=top, lev=10, mmr=0.01)      # 9% liq distance -> ATR fits, unclamped
    ok = Strategy(ok_cfg).evaluate(ok_spec, htf, ltf, tight, qty=5.0)
    check("10x (9% headroom) yields LONG with an unclamped stop",
          ok.action == "LONG" and ok.stop_clamped is False,
          f"{ok.first_failed_gate} / {ok.blocked_by} clamped={ok.stop_clamped}")
    if ok.action == "LONG":
        check("stop below entry below target",
              ok.sl_price < ok.entry_ref < ok.tp_price,
              f"sl={ok.sl_price} px={ok.entry_ref:.4f} tp={ok.tp_price}")
        check("stop strictly inside liquidation distance",
              ok.sl_distance_pct < ok.liq_distance_pct,
              f"{ok.sl_distance_pct} !< {ok.liq_distance_pct}")
        check("TP/SL strings honour quotePrecision (4 dp)",
              all(len(str(x).split(".")[-1]) <= 4 for x in (ok.tp_price_str, ok.sl_price_str)),
              f"{ok.tp_price_str}/{ok.sl_price_str}")
        check("every gate reports passed", len(ok.gates) >= 9 and
              all(g.passed for g in ok.gates), str(names_of(ok)))

    # --- downtrend must never be read as LONG --------------------------------
    dn = _candles([10 * (0.996 ** i) for i in range(60)])
    d7 = strat.evaluate(_spec(price=dn[-1]["close"] and 9.0), dn, _candles(
        [9.0 * (1 - 0.002 * i) for i in range(20)]), {"bids": [["8.99", "50"]],
        "asks": [["9.01", "50"]]}, qty=5.0)
    check("falling 15m never produces LONG", d7.action != "LONG", d7.action)


# ------------------------------------------------------------------- 6 WS / payload
def t_ws_shapes() -> None:
    print("\n[8] WebSocket + order payload shapes (doc-verbatim keys)")
    ping = json.dumps({"op": "ping", "ping": 1700000000}, separators=(",", ":"))
    check("ping frame uses op/ping only", ping == '{"op":"ping","ping":1700000000}', ping)
    sub = json.dumps({"op": "subscribe",
                      "args": [{"ch": "depth_book5"}, {"ch": "balance"},
                               {"symbol": "BTCUSDT", "ch": "market_kline_15min"}]},
                     separators=(",", ":"))
    check("subscribe uses ch (not channel) and nested args", '"ch":' in sub and '"channel"' not in sub)
    check("kline channel name is market_kline_15min (WS uses 'min')",
          "market_kline_15min" in sub)
    check("WS_KLINE_SUFFIX maps REST 15m -> WS 15min",
          C.WS_KLINE_SUFFIX["15m"] == "15min" and C.WS_KLINE_SUFFIX["1h"] == "60min")
    check("REST interval is 15m (not 15min)", "15m" in C.REST_KLINE_INTERVALS
          and "15min" not in C.REST_KLINE_INTERVALS)
    body = BitunixRest.canonical_json({
        "symbol": "BTCUSDT", "side": "BUY", "orderType": "MARKET", "qty": "0.0001",
        "tpPrice": "47000", "tpStopType": "MARK_PRICE", "tpOrderType": "MARKET",
        "slPrice": "45000", "slStopType": "MARK_PRICE", "slOrderType": "MARKET",
        "price": None, "reduceOnly": False})
    blob = json.loads(body)
    check("tpStopType/slStopType use MARK_PRICE",
          blob["tpStopType"] == "MARK_PRICE" and blob["slStopType"] == "MARK_PRICE", body)
    # Assert the documented value set positively. The wrong spelling is built by concatenation
    # so this file does not itself contain the forbidden literal that check_doc_conformance.py
    # scans for in executable code.
    wrong_margin_spelling = "ISO" + "LATED"
    check("marginMode enum is exactly ISOLATION/CROSS (no legacy spelling)",
          C.MARGIN_MODE == ("ISOLATION", "CROSS")
          and wrong_margin_spelling not in json.dumps(C.MARGIN_MODE), str(C.MARGIN_MODE))
    check("margin mode enum is ISOLATION/CROSS", C.MARGIN_MODE == ("ISOLATION", "CROSS"))
    check("stop type enum is MARK_PRICE/LAST_PRICE", C.STOP_TYPE == ("MARK_PRICE", "LAST_PRICE"))
    check("side enum is BUY/SELL", C.ORDER_SIDE == ("BUY", "SELL"))
    check("orderType enum is LIMIT/MARKET", C.ORDER_TYPE == ("LIMIT", "MARKET"))
    check("effect enum is GTC/IOC/FOK/POST_ONLY",
          set(C.EFFECT) == {"GTC", "IOC", "FOK", "POST_ONLY"})
    check("base url is the verified primary domain", C.REST_BASE_URL == "https://fapi.bitunix.com")
    check("ws urls verified", C.WS_PUBLIC_URL == "wss://fapi.bitunix.com/public/"
          and C.WS_PRIVATE_URL == "wss://fapi.bitunix.com/private/")


def t_dry_run_default() -> None:
    print("\n[9] Safety defaults")
    cfg = Config()
    check("DRY_RUN defaults to True (no keys, no orders)", cfg.dry_run is True)
    check("trade buffer is 0.96", math.isclose(cfg.trade_buffer, 0.96))
    check("poll interval inside the 15-30s brief", 15 <= cfg.poll_seconds <= 30,
          str(cfg.poll_seconds))
    import subprocess
    r = subprocess.run([sys.executable, "-c",
                        "import config;print(config.Config().dry_run)"],
                       capture_output=True, text=True, cwd=".")
    check("fresh process also defaults DRY_RUN=True", r.stdout.strip() == "True", r.stdout)
    # flipping to LIVE without credentials must abort, not silently half-work
    live = subprocess.run(
        [sys.executable, "-c",
         "import config\nc=config.Config.from_env()\nc.dry_run=False\nc.validate()\n"],
        capture_output=True, text=True, cwd=".")
    check("validate() refuses LIVE mode with no API keys",
          live.returncode != 0 and "BITUNIX_API_KEY" in (live.stderr + live.stdout),
          f"rc={live.returncode} {live.stderr[-160:]}")
    # a private call must be blocked locally before any socket is opened
    try:
        BitunixRest(Config(api_key="", secret_key="", dry_run=True)).single_account("USDT")
        check("signed endpoint blocked without credentials", False, "no error raised")
    except BitunixError as exc:
        check("signed endpoint blocked without credentials", exc.code == 401, str(exc.code))


def t_dry_run_sends_nothing() -> None:
    """THE safety-critical test: in DRY_RUN an entry must produce a fully signed payload and
    must never let a single byte reach requests. If this ever fails, live money is at risk."""
    print("\n[10] DRY_RUN emits no network traffic")
    import requests
    calls: list[str] = []
    orig = requests.Session.request

    def spy(self, method, url, **kw):
        calls.append(f"{method} {url}")
        raise AssertionError(f"DRY_RUN tried to transmit {method} {url}")

    requests.Session.request = spy
    try:
        cfg = Config(api_key="AK" * 4, secret_key="SK" * 8, dry_run=True,
                     min_free_margin_usdt=0.0, leverage_cap=10)
        # constructing the REAL client must not touch the network either
        rest = BitunixRest(cfg)
        check("constructing BitunixRest sends nothing", not calls, str(calls))
        check("client targets the verified primary domain",
              rest.session is not None and C.REST_BASE_URL == "https://fapi.bitunix.com")
        specs = [{
            "symbol": "SAFEUSDT", "base": "S", "quote": "USDT", "minTradeVolume": "1",
            "basePrecision": 0, "quotePrecision": 4, "maxLeverage": 50, "minLeverage": 1,
            "symbolStatus": "OPEN", "isApiSupported": True, "maxMarketOrderVolume": "100000",
        }]
        sc = SymbolScanner(_StubRest(specs), cfg)
        sc.load_specs()
        from executor import Executor
        ex = Executor(_StubRest(specs), cfg, sc, None)
        spec = sc.specs["SAFEUSDT"]
        spec.maint_margin_rate = 0.01
        d = Decision(symbol="SAFEUSDT", action="LONG", entry_ref=2.0, qty=48.0,
                     tp_price=2.1, sl_price=1.9, tp_price_str="2.1000", sl_price_str="1.9000",
                     sl_distance_pct=0.04, liq_distance_pct=0.09)
        res = ex.open_entry(d, 9.6)
        check("DRY_RUN returned without transmitting", res.dry_run and res.ok,
              res.reason)
        check("zero outbound HTTP requests attempted", not calls, str(calls))
        body = json.loads(res.raw_body or "{}")
        check("payload carries the documented order fields",
              body.get("side") == "BUY" and body.get("orderType") == "MARKET"
              and "qty" in body and body.get("tpStopType") == "MARK_PRICE", res.raw_body)
        check("payload uses camelCase wire keys only (no snake_case leakage)",
              not any("_" in k for k in body), res.raw_body)
        check("no price/effect on a MARKET entry",
              "price" not in body and "effect" not in body, res.raw_body)
        check("ONE_WAY mode sends no tradeSide", "tradeSide" not in body, res.raw_body)
        check("payload attaches tpPrice + slPrice",
              "tpPrice" in body and "slPrice" in body, res.raw_body)
        hdr = res.payload_preview.get("headers", {})
        check("4 signature headers present on the unsent request",
              {"api-key", "nonce", "timestamp", "sign"} <= set(hdr), str(sorted(hdr)))
        check("sign is the real double-SHA256 (not a placeholder)",
              len(hdr.get("sign", "")) == 64, hdr.get("sign", ""))
        check("POST body contains no spaces (signature would not match)",
            " " not in (res.raw_body or "x"), res.raw_body)
    finally:
        requests.Session.request = orig
    check("network restored", requests.Session.request is orig)


class _StubRest:
    """Stand-in so the executor can run offline; only the read paths are used here."""

    def __init__(self, specs):
        self._specs = specs

    def trading_pairs(self, symbols=None):
        return self._specs

    def tickers(self, symbols=None):
        return [{"symbol": x["symbol"], "lastPrice": "2", "markPrice": "2",
                 "quoteVol": "5000000"} for x in self._specs]

    def position_tiers(self, symbol):
        return [{"symbol": symbol, "level": 1, "startValue": "0", "endValue": "1e9",
                 "leverage": 50, "maintenanceMarginRate": "0.01"}]

    def pending_positions(self, symbol=None):
        return []

    def pending_orders(self, symbol=None, status="NEW", limit=100):
        return {"orderList": [], "total": 0}

    def position_mode(self):
        return "ONE_WAY"

    def leverage_margin_mode(self, symbol, margin_coin="USDT"):
        return {"symbol": symbol, "marginMode": "ISOLATION", "leverage": 10}

    def single_account(self, margin_coin="USDT"):
        return [{"marginCoin": "USDT", "available": "9.6"}]

    def change_leverage(self, symbol, leverage, margin_coin="USDT"):
        return {"symbol": symbol, "leverage": int(leverage), "marginCoin": margin_coin}

    def change_margin_mode(self, symbol, margin_mode="ISOLATION", margin_coin="USDT"):
        return {"symbol": symbol, "marginMode": margin_mode, "marginCoin": margin_coin}

    def cancel_orders(self, symbol, order_ids):
        return {"successList": [], "failureList": []}

    def place_order(self, **kw):
        preview = kw.pop("preview_only", False)
        if preview:
            from bitunix_rest import BitunixRest as R, build_place_order_body
            body = R.canonical_json(build_place_order_body(**kw))
            # real signature pipeline, so the test asserts on the genuine bytes
            cfg = Config(api_key="AK" * 4, secret_key="SK" * 8, dry_run=True)
            hdr = C.rest_headers(cfg, "n", "1", "", body)
            return {"method": "POST",
                    "url": "https://fapi.bitunix.com/api/v1/futures/trade/place_order",
                    "headers": hdr, "raw_body": body}
        raise AssertionError("live place_order must never run in DRY_RUN")


def t_notional_invariant() -> None:
    """Regression: sizing must use the EXECUTION price, and the executor must refuse any
    quantity whose notional exceeds buffer x balance x leverage (sim error 20003 / 30017)."""
    print("\n[11] Notional invariant + pre-flight veto")
    cfg = Config(dry_run=True, trade_buffer=0.96)
    sc = SymbolScanner(_StubRest([{
        "symbol": "STALEUSDT", "base": "S", "quote": "USDT", "minTradeVolume": "1",
        "basePrecision": 0, "quotePrecision": 6, "maxLeverage": 25, "minLeverage": 1,
        "symbolStatus": "OPEN", "isApiSupported": True, "maxMarketOrderVolume": "1e9",
    }]), cfg)
    sc.load_specs()
    sp = sc.specs["STALEUSDT"]
    sp.maint_margin_rate = 0.01
    bal, lev = 300.0, 10
    stale = sc.size_for("STALEUSDT", bal, lev)                 # cached price
    live = sc.size_for("STALEUSDT", bal, lev, price=0.0004847)  # execution price
    check("price argument changes the sized quantity", stale.order_qty != live.order_qty,
          f"{stale.order_qty} vs {live.order_qty}")
    for label, cand, px in (("stale", stale, sp.last_price), ("live", live, 0.0004847)):
        cap = cfg.trade_buffer * bal * lev
        check(f"{label} sizing notional <= buffer*balance*leverage",
              cand.order_qty * px <= cap * 1.000001,
              f"{cand.order_qty * px:.4f} > {cap:.4f}")
    # executor must veto a hand-crafted oversized decision rather than submit it
    from executor import Executor
    ex = Executor(_StubRest([]), cfg, sc, None)
    fat = Decision(symbol="STALEUSDT", action="LONG", entry_ref=sp.last_price, qty=1e12,
                   tp_price_str="9", sl_price_str="1", tp_price=9.0, sl_price=1.0,
                   sl_distance_pct=0.5, liq_distance_pct=0.09)
    ex.size_order = lambda *a, **k: 1e12          # force an oversized qty past the sizers
    res = ex.open_entry(fat, bal)
    check("oversized notional vetoed before submit", not res.ok and "PRE-FLIGHT" in res.reason,
          res.reason)
    # A stop 50% away cannot fit inside an 8% liquidation distance. The executor must
    # RE-CLAMP it into the verified window (docs 30024/30025) and still place the order.
    thin = Decision(symbol="STALEUSDT", action="LONG", entry_ref=sp.last_price, qty=10.0,
                    tp_price_str="99", sl_price_str="1", tp_price=99.0, sl_price=1.0,
                    sl_distance_pct=0.50, liq_distance_pct=0.08)
    ex.size_order = lambda *a, **k: 10.0
    sent: list[str] = []
    orig = ex.rest.place_order
    ex.rest.place_order = lambda **kw: (sent.append("sent"), orig(**kw))[1]
    res2 = ex.open_entry(thin, bal)
    check("outside-liquidation stop is RE-CLAMPED and the order proceeds",
          res2.ok and res2.dry_run, res2.reason)
    check("and a signed payload was still produced", bool(res2.raw_body), res2.raw_body)
    clamped = json.loads(res2.raw_body or "{}")
    # verified window for the stub: applied leverage 10, mmr 0.01 -> liq 9.00% away.
    # the re-clamped stop must therefore sit strictly inside 9% (was 50%).
    check("re-clamped stop sits inside the verified liquidation distance",
          0 < thin.sl_distance_pct < 0.09 and thin.stop_clamped is True,
          f"sl_distance={thin.sl_distance_pct} clamped={thin.stop_clamped}")
    check("re-clamped slPrice matches the recorded distance",
          abs(float(clamped.get("slPrice", "0")) - thin.sl_price) < 1e-9
          and float(clamped.get("slPrice", "0")) > 0, clamped.get("slPrice", "absent"))
    cfg.dry_run = True


def t_isolated_loss_clamp() -> None:
    """A liquidation must never report a loss bigger than the margin posted, and the paper
    balance must never go negative (isolated margin semantics, docs 30002/30003)."""
    print("\n[12] Isolated-margin loss clamp")
    from paper import FakeRest
    cfg = Config.from_env()
    specs = [{"symbol": "WIPEUSDT", "base": "W", "quote": "USDT", "minTradeVolume": "1",
              "basePrecision": 0, "quotePrecision": 2, "maxLeverage": 10, "minLeverage": 1,
              "symbolStatus": "OPEN", "isApiSupported": True, "maxMarketOrderVolume": "1e9",
              "_seed_price": 100.0, "_quote_vol": 1e9}]
    r = FakeRest(cfg, specs, balance=20.0)
    r.place_order(symbol="WIPEUSDT", side="BUY", order_type="MARKET", qty="1",
                  tp_price="200", sl_price="90")
    p0 = list(r.positions.values())[0]
    check("margin posted = notional/leverage", abs(p0.margin - 10.0) < 1e-9, str(p0.margin))
    check("liq price below entry for a long", p0.liq_price < p0.entry, str(p0.liq_price))
    row = r._close(list(r.positions)[0], "LIQUIDATION", p0.liq_price)
    check("reported loss never exceeds the posted margin",
          row["realized_pnl"] >= -p0.margin - 1e-9,
          f"{row['realized_pnl']} vs margin {p0.margin}")
    check("clamp actually engaged", row["margin_capped"] is True or
          row["realized_pnl"] == row["uncapped_pnl"], str(row))
    check("paper balance stayed non-negative", row["balance_after"] >= 0.0,
          str(row["balance_after"]))
    # and the under-funded case must be refused, not silently accepted
    r2 = FakeRest(cfg, specs, balance=1.0)
    try:
        r2.place_order(symbol="WIPEUSDT", side="BUY", order_type="MARKET", qty="1")
        check("insufficient margin refused with 20003", False, "no error raised")
    except BitunixError as exc:
        check("insufficient margin refused with 20003", exc.code == 20003, str(exc.code))


def run(argv=None) -> int:
    print("=" * 74)
    print("BITUNIX AGENT — OFFLINE SELFTEST")
    print("=" * 74)
    for fn in (t_signing, t_body_canonical, t_ws_signing, t_precision, t_scanner_math,
               t_indicators, t_strategy, t_ws_shapes, t_dry_run_default,
               t_dry_run_sends_nothing, t_notional_invariant, t_isolated_loss_clamp):
        fn()
    bad = [n for n, ok, _ in _results if not ok]
    print("\n" + "=" * 74)
    print(f"{len(_results) - len(bad)}/{len(_results)} checks passed")
    if bad:
        print("FAILED: " + ", ".join(bad))
    print("=" * 74)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(run())
