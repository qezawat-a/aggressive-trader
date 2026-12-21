"""Cache REAL Bitunix public market data into `fixtures/` so paper mode runs offline.

Uses only documented, unauthenticated endpoints:
  GET /api/v1/futures/market/trading_pairs
  GET /api/v1/futures/market/tickers
  GET /api/v1/futures/market/kline?symbol=&interval=5m|15m&limit=200
  GET /api/v1/futures/position/get_position_tiers?symbol=

Rate limit respected: 10 req/sec/IP (we sleep ~0.15s between calls).
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request

from config import REST_BASE_URL

FIXDIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
KLINE_KEEP = ("open", "high", "low", "close", "baseVol", "quoteVol", "time")
PAIR_KEEP = ("symbol", "base", "quote", "minTradeVolume", "basePrecision", "quotePrecision",
             "maxLeverage", "minLeverage", "maxMarketOrderVolume", "symbolStatus",
             "isApiSupported", "priceProtectScope")
TIER_KEEP = ("symbol", "level", "startValue", "endValue", "leverage", "maintenanceMarginRate")


def _get(path: str) -> dict:
    req = urllib.request.Request(REST_BASE_URL + path,
                                 headers={"User-Agent": "bitunix-agent/1.0",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        payload = json.loads(r.read().decode("utf-8"))
    if payload.get("code") != 0:
        raise RuntimeError(f"API error {payload.get('code')}: {payload.get('msg')} on {path}")
    return payload


def dump(name: str, obj) -> None:
    os.makedirs(FIXDIR, exist_ok=True)
    with open(os.path.join(FIXDIR, name), "w", encoding="utf-8") as fh:
        json.dump(obj, fh, separators=(",", ":"))
    print(f"  wrote fixtures/{name}")


def main(symbols: list[str]) -> int:
    print(f"fetching from {REST_BASE_URL}")
    time.sleep(0.15)
    pairs = _get("/api/v1/futures/market/trading_pairs").get("data") or []
    print(f"trading_pairs: {len(pairs)} contracts")
    subset = [{k: p.get(k) for k in PAIR_KEEP if k in p}
              for p in pairs if p.get("symbol") in symbols]
    dump("trading_pairs.json", subset)

    time.sleep(0.15)
    tickers = _get("/api/v1/futures/market/tickers").get("data") or []
    dump("tickers.json", {t["symbol"]: {k: t.get(k) for k in
                                        ("markPrice", "lastPrice", "quoteVol", "baseVol")}
                          for t in tickers if t.get("symbol") in symbols})

    for sym in symbols:
        for interval in ("5m", "15m"):
            time.sleep(0.15)
            data = _get(f"/api/v1/futures/market/kline?symbol={sym}&interval={interval}"
                        f"&limit=200&type=LAST_PRICE").get("data") or []
            data = sorted(({k: c.get(k) for k in KLINE_KEEP if k in c} for c in data),
                          key=lambda c: int(float(c.get("time", 0))))
            dump(f"kline_{sym}_{interval}.json", data)
            print(f"  {sym} {interval}: {len(data)} candles")
        time.sleep(0.15)
        tiers = _get(f"/api/v1/futures/position/get_position_tiers?symbol={sym}").get("data") or []
        dump(f"tiers_{sym}.json", [{k: t.get(k) for k in TIER_KEEP if k in t} for t in tiers])
    print("done. Now:  python main.py paper --balance 0.09")
    return 0


if __name__ == "__main__":
    syms = sys.argv[1:] or ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "LTCUSDT"]
    raise SystemExit(main(syms))
