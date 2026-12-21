# Bitunix Futures Trading Agent

Hybrid REST-polling + WebSocket-streaming agent for Bitunix USDT-M futures, built only from
endpoints, parameter names, enum values and WebSocket schemas verified against the official
docs (`https://www.bitunix.com/api-docs/futures/`, base `https://fapi.bitunix.com`) and
cross-checked against live production traffic.

Read **`VERIFICATION.md`** first — it is the endpoint/channel checklist with the evidence.
**`SKILL_CROSSCHECK.md`** records an independent mechanical re-verification of this codebase
against the `bitunix-debugging` / `bitunix-official-docs` skill (22/22 endpoints, 0 param
mismatches) plus four defects found in that skill's own extraction tooling.

```
.github/workflows/ ci.yml (selftest matrix + live read-only probe) + release.yml (auto tag)
config.py          env + the single source of truth for every verified enum literal
bitunix_rest.py    signed REST client (37 verified endpoints), rate budgets, retry rules
bitunix_ws.py      async public/private WebSocket client, ping keepalive, backoff reconnect
symbol_scanner.py  low-minimum symbol scanner + ranked startup report
strategy.py        8-gate entry filter (spread/liquidity/trend/reclaim/volume/risk)
executor.py        single-position, isolated, max-leverage sizing + signed payload preview
main.py            CLI: scan | run | paper | backtest | selftest
paper.py           deterministic fake exchange (offline paper + real-candle replay)
fetch_fixtures.py  caches live public candles/specs so paper mode needs no network
selftest.py        101 offline checks
```

---

## 0. Install

```bash
cd bitunix-agent
python3 -m venv .venv && source .venv/bin/activate      # Python 3.10+
pip install -r requirements.txt
cp .env.example .env
```

No `BITUNIX_API_KEY` is needed for steps 1–4. Keys are only required by `run`/live.

---

## 1. Prove the API understanding (no keys, no orders)

```bash
python main.py selftest
```

```
101/101 checks passed
```

Twelve groups, all offline: the double-SHA-256 signature vector, the `id1uid200` query
canonical form, spaceless POST bodies, WS login signing (SECONDS not ms), precision flooring,
scanner eligibility math, every strategy gate, doc-verbatim enum literals, and:

* **[10] DRY_RUN emits no network traffic** — monkeypatches `requests.Session.request` so a
  single attempted byte fails the suite, and asserts the unsent payload uses camelCase wire keys
  (`orderType`/`tpPrice`/`tpStopType`), carries no `price`/`effect`/`tradeSide` for a ONE_WAY
  MARKET entry, and holds a real 64-hex signature.
* **[11] Notional invariant + pre-flight veto** — proves sizing off a stale price changes the
  quantity, and that an oversized notional or an out-of-range stop is refused *before* transmit.
* **[12] Isolated-margin loss clamp** — a liquidation can never report a loss larger than the
  margin posted, and the paper balance can never go negative.

---

## 2. Live scanner against production (public endpoints, still no keys)

```bash
python main.py scan --balance 0.9      # simulate a 0.9 USDT margin balance
python main.py scan --balance 0.09     # the brief's micro-balance case
```

This really calls `GET /api/v1/futures/market/trading_pairs` (812 contracts), `/market/tickers`
and `/position/get_position_tiers`, then prints only contracts whose reachable notional
`balance x 0.96 x maxLeverage` clears that symbol's own `minTradeVolume`, with the quantity
floored to `10**-basePrecision`.

---

## 3. Paper trading with a 0.09 USDT balance on the fake exchange

```bash
python main.py paper --balance 0.09 --cycles 60
LEVERAGE_CAP=10 MIN_FREE_MARGIN_USDT=0.0 python main.py paper --balance 0.09 --cycles 60
```

The second line is the one that trades: at a 10x cap the stop fits inside the liquidation
distance, and the 0.09 USDT run produced 4 closes (3 take-profit, 1 stop-loss, 0 liquidations).
With no cap the same run stays flat for the reason explained further down.

`paper` runs the **same** `symbol_scanner` / `strategy` / `executor` code as live, with
`paper.FakeRest` swapped in as the transport. That fake exchange enforces the documented
failure modes, so a wrong assumption shows up as an error instead of a silent profit:

| Simulated rejection | Documented code |
|---|---|
| qty below `minTradeVolume` | `30017` |
| margin + taker fee exceeds available balance | `20003` |
| leverage outside `minLeverage..maxLeverage` | `20005` |
| a second concurrent position | `20002` |
| leverage ceiling reduced by position tier | applied leverage < requested |

Offline (built-in universe), or cached first for real data:

```bash
python fetch_fixtures.py BTCUSDT ETHUSDT SOLUSDT XRPUSDT DOGEUSDT LINKUSDT AKEUSDT
python main.py paper --balance 0.09 --cycles 60
```

### Backtest with real candles + fake exchange

```bash
python main.py backtest --balance 300
LEVERAGE_CAP=10 python main.py backtest --balance 300 --cycles 100
```

Replays cached 5m/15m candles one *closed* bar at a time (a bar is only visible once
`time + interval <= now`, so it cannot peek ahead), then resolves TP/SL/liquidation against each
bar's real high/low and writes `trades.jsonl`.

---

## 4. DRY_RUN live loop

```bash
# .env keys unset is fine for discovery; add them to exercise the private WS channels
python main.py run
```

Observed behaviour with no keys — it degrades honestly instead of inventing a balance:

```
reconciled from REST: available=0.0 position=none
trading_pairs returned 812 contracts
no usable API credentials — balance discovery skipped (401)
NO symbol's minimum order is reachable with this balance. See rejects below.
  no_margin_budget  60
```

With keys present, `DRY_RUN=true` still sends **nothing**. On a qualifying signal it logs the
exact request it *would* send, correctly signed:

```
--- SIGNED PLACE_ORDER PAYLOAD (DRY_RUN, NOT SENT) ---
  api-key: ...
  nonce: ...
  timestamp: 1797810000000
  sign: <sha256(sha256(nonce+ts+apikey+""+body)+secret)>
  POST https://fapi.bitunix.com/api/v1/futures/trade/place_order
  body: {"symbol":"XRPUSDT","side":"SELL","orderType":"MARKET","qty":"11",
         "tpPrice":"0.7421","tpStopType":"MARK_PRICE","tpOrderType":"MARKET",
         "slPrice":"0.7829","slStopType":"MARK_PRICE","slOrderType":"MARKET",
         "clientId":"bu1797810000abcd"}
--- end payload ---
```

---

## 5. Going live (deliberately awkward)

```bash
# 1. create a key at https://www.bitunix.com/account/api-management,
#    restrict it to Trade only, and bind your IP (error 10004 = not in whitelist)
# 2. put BITUNIX_API_KEY / BITUNIX_SECRET_KEY in .env
# 3. confirm the payload preview looks right
# 4. then flip:
DRY_RUN=false python main.py run --live
```

---

## What the risk arithmetic actually says

Run the scanner at the leverage the brief asks for and read the `LIQ DIST` column, which is
the isolated liquidation distance `1/leverage − maintenanceMarginRate` from the tier endpoint:

| contract | max leverage | liq distance | a stop that fits? |
|---|---|---|---|
| BTCUSDT | 200x | ~0.20% | no — tighter than one 5m candle |
| XRPUSDT | 100x | ~0.50% | no |
| AKEUSDT | 25x | ~2.00% | borderline |
| capped 10x | 10x | ~9.00% | yes |

Two conclusions, both arithmetic rather than opinion:

1. **Full balance at maximum leverage is self-defeating.** A 15m EMA trend plus a 5m momentum
   reclaim implies recent candle ranges of a few tenths of a percent, and a stop must sit
   *inside* the liquidation distance — so at 100–200x there is no price that clears noise *and*
   avoids liquidation. `strategy.py` therefore returns `HOLD`, and the paper/backtest runs above
   show it staying flat by design rather than by luck.
2. **The micro-balance constraint almost never binds; the leverage constraint always does.**
   `0.09 × 0.96 × 200 ≈ $17` of notional clears most `minTradeVolume` thresholds. What blocks
   trading is `inside_liquidation` / `liq_headroom`. Measured on 1,050 real-candle evaluations
   with the strict defaults: 47 setups reached the risk gates, `inside_liquidation` vetoed 40,
   `liq_headroom` vetoed the remaining 7 — **0 signals**. Capping leverage at 10x turns those same
   47 into tradable setups, which is the cleanest proof that leverage, not the balance, is binding.

`LEVERAGE_CAP` is provided for exactly this reason, and `executor.open_entry` **re-reads the
applied leverage** (`get_leverage_margin_mode`) and re-runs the liquidation check before
submitting. Bitunix caps leverage by position tier, so the applied value can be lower than the
requested maximum, which brings liquidation *closer* than the strategy assumed. That ordering
matters: a first version of this code sized off a stale scan-time price and applied the
tier-capped leverage, sized a quantity whose notional exceeded the affordable margin — the exchange would have
answered error `20003`. The executor now sizes from `decision.entry_ref` (the live book mid)
and refuses in a `PRE-FLIGHT veto` before submitting.

## Design decisions worth knowing

- **REST is authoritative, WebSocket is a fast mirror.** `/market/kline` returns *only closed*
  candles, and a live probe confirmed the WS kline push `{o,h,l,c,b,q}` carries **no candle
  timestamp** — so the WS stream cannot decide which bar just closed. Signals come from REST;
  the WS feeds live book depth and instant fill/close notification.
- **Reconnect = reconcile.** On every reconnect the private client re-logs-in, replays
  subscriptions, and then re-reads balance/positions/orders over REST, because pushes missed
  while down are gone forever.
- **No liquidation channel exists.** Bitunix pushes no dedicated event; a forced close arrives as
  a position/order close whose `realizedPNL ≈ −margin`. Those exits are labelled
  `LIQUIDATION_OR_FULL_MARGIN_LOSS` rather than silently reported as `STOP_LOSS`.
- **`change_margin_mode` only while flat** — the docs forbid it with an open position or order
  (error `20006`); the executor enforces that ordering.
- **`clientId` is generated per attempt**, since a duplicate returns error `30042`.

## Two doc bugs noticed while verifying

- `place_order`'s curl example body uses `"tpStopType":"MARK"` while its own parameter table
  (and every TP/SL page) says `MARK_PRICE`/`LAST_PRICE`. The table is used; `MARK` is rejected.
- The WebSocket unsubscribe parameter table says `ch`, but its example uses `channel`.
  `ch` is what works (confirmed on the live subscribe path).
- `get_position_tiers` is marked IP-rate-limited and **worked without auth headers** in a live
  probe, unlike every other `/position` route.

## Verification status — read before going live

| Path | Status | Evidence |
|---|---|---|
| Public REST (trading_pairs / tickers / kline / depth / position_tiers) | **VERIFIED LIVE** | real calls, 812 contracts, `code:0` |
| Scanner + ranked low-minimum report | **VERIFIED LIVE** | 45 eligible at 0.09 USDT; 558 tradable contracts seen |
| Live `run` loop: poll → 15m/5m kline → depth → 8 gates → sizing | **VERIFIED LIVE** | produced a real `SIGNAL SHORT EGLDUSDT qty=8 entry~2.6905 tp=2.652 sl=2.718 (risk 1.02% / liq 2.50%, spread 3.7bps)` from production data |
| Public WebSocket: connect, subscribe, ping/pong, reconnect, re-subscribe, interval switch | **VERIFIED LIVE** | production pushes; 2.0 s reconnect; `1min`→`15min` switch confirmed (old channel stopped) |
| DRY_RUN emits **zero** bytes | **VERIFIED** | `requests.Session.request` is monkeypatched in the test; any attempt fails the suite |
| Signed payload shape (camelCase, spaceless body, real double-SHA-256) | **VERIFIED** | signature independently recomputed and matched; 22/22 endpoints matched the official parameter tables |
| Strategy / executor / TP-SL / liquidation / telemetry logic | **VERIFIED against fake exchange** | real candles replayed; `paper.py` enforces documented errors 20002 / 20003 / 20005 / 30017 |
| **Signed REST** (`/account`, `change_margin_mode`, `change_leverage`, `place_order`, `/tpsl/*`) | ⚠ **NEVER SENT** | no API key existed in the build environment |
| **Private WebSocket login success** | ⚠ **NOT VERIFIED** | only the rejection path was observable (`result:false` with a bogus key) |
| **A real order on Bitunix** | ⚠ **NOT VERIFIED** | this code has never placed a live order |

The three ⚠ rows are exactly why `DRY_RUN=true` is the default. Everything provable without your
credentials has been proven against production. What is *not* proven is the part that moves money:
whether the server accepts my signature, whether `change_margin_mode` succeeds from your account's
current state, and whether an entry carrying attached `tpPrice`/`slPrice` is accepted in one
round-trip.

### Closing the gap, in the safest order

1. **Read-only signature check.** Call `GET /api/v1/futures/account?marginCoin=USDT` and
   `GET /api/v1/futures/account/position_mode` through `BitunixRest`. A populated dict back means
   the signer is accepted. `10007` = signature, `10011` = clock drift, `10004` = IP whitelist.
2. **Private socket.** `python main.py run --dry` — watch for
   `login OK (tpsl channel now auto-pushing)` and then balance/position pushes.
3. **Read the logged payload** and check `qty`, `tpPrice`, `slPrice` against what you intend.
4. **Go live Small.** `LEVERAGE_CAP=10 DRY_RUN=false python main.py run` — keeping the cap means
   the stop can actually fit inside the liquidation distance.

Give the API key **no withdrawal permission** and bind it to your IP before step 4.

## Risk

This places real leveraged orders against real funds with one mis-click of a config file. A
0.09–0.9 USDT balance at 100–200x isolated will be liquidated by ordinary price noise.
`DRY_RUN=true` is the default for a reason; keep it there until you have read the signed payload
in `--dry` output and the `LIQ DIST` column, and never give an API key withdrawal permission.
