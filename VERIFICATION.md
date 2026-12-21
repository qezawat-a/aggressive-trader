# Bitunix Futures API — Verification Checklist

All items below were read from the **official** doc pages and, where the endpoint is
unauthenticated, re-confirmed by a live probe against `https://fapi.bitunix.com`
(probe date: 2026-12-21).

Doc root: `https://www.bitunix.com/api-docs/futures/...`
Official demo repo linked by the docs: **`https://github.com/BitunixOfficial/open-api`**

> ⚠️ Two corrections to the task brief, found during verification:
> 1. Margin mode enum is **`ISOLATION`** / `CROSS` — **not** `ISOLATED`.
> 2. The TP/SL trigger enum is **`MARK_PRICE`** / **`LAST_PRICE`** (the `place_order`
>    curl *example* body shows `"tpStopType":"MARK"`, which contradicts its own
>    parameter table; the parameter table is authoritative and is what we use).

---

## 1. Auth / Signing / Errors

| Item | Verified value | Doc page |
|---|---|---|
| REST base URL | `https://fapi.bitunix.com` (Primary Domain) | `common/introduction` |
| Required headers | `api-key`, `nonce`, `timestamp`, `sign`, `Content-Type: application/json` | `common/introduction` |
| `nonce` | random string, 64-bit, caller generated (error `10010` if length ≥ 64) | `common/sign`, `ErrorCode/error_code` |
| `timestamp` | **milliseconds**, must be within **60 000 ms** of server time (error `10011`) | `common/sign` |
| Query canonical form | all queryParams sorted ascending by key, concatenated `k1v1k2v2…`, no separators/spaces | `common/sign` |
| Body canonical form | JSON string with **all spaces removed**; transmitted bytes must be byte-identical to the signed string | `common/sign` |
| Signature | `digest = SHA256(nonce + timestamp + api-key + queryParams + body)`; `sign = SHA256(digest + secretKey)` (double SHA-256, lowercase hex) | `common/sign` |
| WS signature | `params = sort-ASCII-concat(params minus sign)`; `digest = SHA256(nonce + timestamp + apiKey + params)`; `sign = SHA256(digest + secretKey)` | `common/sign` |
| WS auth fields | `apiKey`, `timestamp` (**seconds**), `nonce`, `sign` | `websocket/prepare/WebSocket` |
| Response envelope | `{"code":0,"data":…,"msg":"Success"}` — HTTP 200 even on business errors | `common/introduction` |

### Error codes used in code (from `ErrorCode/error_code`)
`0` Success · `10003` api-key empty · `10005`/`10006` rate limited (retry) ·
`10007` sign error · `10011` timestamp drift · `20001` market not exists ·
`20002` exceeds max open limit · `20003` insufficient balance · `20005` invalid leverage ·
`20006` open orders block leverage/margin change · `30002`/`30003` price beyond liquidation ·
`30016`/`30017` qty below minimum · `30024`/`30025` SL vs liquidation price ·
`30038` TP/SL qty > position size · `30042` clientId duplicate.

---

## 2. Market & Symbol Discovery (public — live-probed)

| Method | Path | Key params | Verified |
|---|---|---|---|
| `GET` | `/api/v1/futures/market/trading_pairs` | `symbols` (csv, optional) | ✅ live — 812 pairs, 811 `OPEN` |
| `GET` | `/api/v1/futures/market/tickers` | `symbols` | ✅ live |
| `GET` | `/api/v1/futures/market/kline` | `symbol`*, `interval`*, `limit`(≤200), `endTime`, `type` ∈ `LAST_PRICE`\|`MARK_PRICE` | ✅ live |
| `GET` | `/api/v1/futures/market/depth` | `symbol`*, `limit` ∈ `1/5/15/50/max` | ✅ live |
| `GET` | `/api/v1/futures/position/get_position_tiers` | `symbol`* | ✅ live (public) |
| `GET` | `/api/v1/futures/market/funding_rate/batch` | `symbols` | documented |

`trading_pairs` response fields actually returned (used by scanner):
`symbol, base, quote, minTradeVolume, basePrecision, quotePrecision, maxLeverage, minLeverage,
defaultLeverage, defaultMarginMode, maxLimitOrderVolume, maxMarketOrderVolume, priceProtectScope,
symbolStatus (OPEN|CANCEL_ONLY|STOP), isApiSupported, minBuyPriceOffset, maxSellPriceOffset,
maxFundingRate, minFundingRate, launchTime[, delistTime]`.

> **No `tickSize` / `stepSize` fields exist.** Tick size is derived:
> price tick = `10**-quotePrecision`, qty step = `10**-basePrecision`. Code must not assume otherwise.
> Live note: `defaultMarginMode` comes back as the **string `"2"`**, not `"Isolation"` — do not parse it.

Rate limit: **10 req/sec/IP** on every market endpoint.

---

## 3. Account, Margin & Tiers (private)

| Method | Path | Params | Verified |
|---|---|---|---|
| `GET` | `/api/v1/futures/account` | `marginCoin`* → `data` is a **list** | doc (`available`,`frozen`,`margin`,`positionMode`,`crossUnrealizedPNL`,`isolationUnrealizedPNL`,`bonus`) |
| `GET` | `/api/v1/futures/account/position_mode` | none → `data.positionMode` ∈ `ONE_WAY`\|`HEDGE` | doc |
| `POST` | `/api/v1/futures/account/change_position_mode` | `positionMode`* | doc |
| `POST` | `/api/v1/futures/account/change_margin_mode` | `marginMode`* ∈ `ISOLATION`\|`CROSS`, `symbol`*, `marginCoin`* | doc — **rejected while positions/orders are open** |
| `POST` | `/api/v1/futures/account/change_leverage` | `symbol`*, `leverage`* (int), `marginCoin`* | doc |
| `GET` | `/api/v1/futures/account/get_leverage_margin_mode` | `symbol`*, `marginCoin`* | doc |
| `GET` | `/api/v1/futures/account/trading_settings` | `symbols` (≤50) | doc |
| `GET` | `/api/v1/futures/position/get_pending_positions` | `symbol`, `positionId` | doc — returns `liqPrice`, `marginMode`, `side` |
| `GET` | `/api/v1/futures/position/get_history_positions` | `symbol` | doc |

---

## 4. Orders & TP/SL

| Method | Path | Params | Verified |
|---|---|---|---|
| `POST` | `/api/v1/futures/trade/place_order` | `symbol`*, `side`* `BUY\|SELL`, `orderType`* `LIMIT\|MARKET`, `qty`*, `price`(LIMIT), `tradeSide`(hedge only) `OPEN\|CLOSE`, `positionId`(close only), `effect` `GTC\|IOC\|FOK\|POST_ONLY`, `clientId`, `reduceOnly`, `tpPrice`, `tpStopType` `MARK_PRICE\|LAST_PRICE`, `tpOrderType`, `tpOrderPrice`, `slPrice`, `slStopType`, `slOrderType`, `slOrderPrice` | doc + demo — **20 req/s/uid** |
| `GET` | `/api/v1/futures/trade/get_pending_orders` | `symbol`,`orderId`,`clientId`,`status` `NEW\|PART_FILLED`,`skip`,`limit`≤100 | doc |
| `GET` | `/api/v1/futures/trade/get_order_detail` | `orderId` \| `clientId` | doc |
| `POST` | `/api/v1/futures/trade/cancel_orders` | `symbol`*, `orderList[{orderId\|clientId}]` | doc |
| `POST` | `/api/v1/futures/trade/flash_close_position` | `positionId`* | doc — **5 req/s/uid** |
| `GET` | `/api/v1/futures/trade/get_history_orders` | `symbol`… | doc |
| TP/SL **method 1** | `POST /api/v1/futures/tpsl/place_order` | `symbol`,`positionId`,`tpPrice`,`tpStopType`,`slPrice`,`slStopType`,`tpOrderType`,`tpOrderPrice`,`slOrderType`,`slOrderPrice`,`tpQty`,`slQty` | doc |
| TP/SL **method 2** | `POST /api/v1/futures/tpsl/position/place_order` | `symbol`,`positionId`,`tpPrice`,`tpStopType`,`slPrice`,`slStopType` (one per position, market-close on trigger) | doc |
| TP/SL **method 3** | `POST /api/v1/futures/tpsl/modify_order` | — | doc |
| TP/SL **method 4** | `POST /api/v1/futures/tpsl/position/modify_order` | — | doc |
| TP/SL cancel | `POST /api/v1/futures/tpsl/cancel_order` | `symbol`*, `orderId`* | doc |
| TP/SL list | `GET /api/v1/futures/tpsl/get_pending_orders` · `GET /api/v1/futures/tpsl/get_history_orders` | `symbol`,`positionId`,`skip`,`limit` | doc |

> Method 2 uses **`tpStopType`**, not `triggerType`. There is no `triggerType` field anywhere in the docs.

---

## 5. WebSocket

| Item | Verified value |
|---|---|
| Public URL | `wss://fapi.bitunix.com/public/` |
| Private URL | `wss://fapi.bitunix.com/private/` |
| Message limit | **max 5 messages/sec** (ping, pong, subscribe, unsubscribe all count) → exceed = disconnect |
| Subscription limit | max 300 channels |
| Keepalive | client sends `{"op":"ping","ping":<unix seconds int>}` → `{"op":"ping","pong":<ts>,"ping":<ts>}` ✅ live-probed |
| Connect ack | `{"op":"connect","ts":…,"data":{"result":true}}` ✅ live-probed |
| Login | `{"op":"login","args":[{"apiKey","timestamp"(int sec),"nonce","sign"}]}` |
| Login ack | `{"op":"login","data":{"result":bool,"nonce":…,"msg":…}}` ✅ live-probed (invalid key → `result:false`) |
| Subscribe | `{"op":"subscribe","args":[{"ch":…,"symbol":…}]}` |
| Unsubscribe | `{"op":"unsubscribe","args":[{"ch":…,"symbol":…}]}` (param table says `ch`; the curl example shows `channel` — we use `ch`) |

### Private channels
`balance` · `position` (event `OPEN/UPDATE/CLOSE`) · `order` (event `CREATE/UPDATE/CLOSE`) ·
`tpsl` — pushed **automatically after login**, `data` is always an **object**, status
`NEW / CANCELED / SYSTEM_CANCELED / FILLED / FAILED`; `FILLED` = trigger fired and child order placed,
**not** full fill. Liquidation arrives as an order/position close event — there is no dedicated
liquidation channel.

### Public channels (exact `ch` strings)
| Channel | `ch` values |
|---|---|
| Kline | `market_kline_1min/3min/5min/15min/30min/60min/2h/4h/6h/8h/12h/1day/3day/1week/1month` and the `mark_kline_*` twins (note WS uses `15min`, REST uses `15m`) |
| Depth | `depth_books`, `depth_book1`, `depth_book5`, `depth_book15` → `data.a` / `data.b` arrays of `["px","qty"]` |
| Ticker (single) | `ticker` → `data{s,o,h,l,la,b,q,}` |
| Tickers (all) | `tickers` → `data[]` incl. best bid/ask `bd,ak,bv,av` |
| Mark/Index/Price | `price` → `data{mp,ip,fr,ft,nft}` |
| Trades | `trade` → `data[]{p,v,s,t}` |

Payload envelope for every push: `{"ch":…,"symbol":…,"ts":…,"data":…}`.

---

## Third-party cross-check

Cloned `github.com/qezawat-a/.agents` (`bitunix-debugging` + `bitunix-official-docs`) and
re-verified this codebase mechanically with their own `extract_params.py` pipeline:
**22/22 endpoints, 0 parameter mismatches**; the liquidation algebra (`1/lev − MMR`, with
leverage clamped to the tier ceiling) and every enum match their tables verbatim. See
`SKILL_CROSSCHECK.md`, which also records four defects found in that skill's tooling (a phantom
`/market/kline` endpoint emitted from `change_log.html`, a 404 doc link, and
`verify_params.py` false positives).

## Live probe log (evidence)

```
GET /api/v1/futures/market/trading_pairs  -> 200 {"code":0,...} 812 pairs, keys match docs table
GET /api/v1/futures/market/kline?symbol=BTCUSDT&interval=15m -> {"code":0,...}
GET /api/v1/futures/market/depth?symbol=BTCUSDT&limit=5      -> bids/asks arrays
GET /api/v1/futures/position/get_position_tiers?symbol=BTCUSDT -> level/leverage/maintenanceMarginRate
wss  subscribe market_kline_1min + depth_book5 + tickers + price -> pushes received
wss  {"op":"ping"}  -> {"op":"ping","pong":...}
wss  {"op":"login"} (bogus key) -> {"op":"login","data":{"result":false,...}}
```
