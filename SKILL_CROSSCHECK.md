# Cross-check: `bitunix-debugging` skill vs. this codebase

Repo cloned: **`github.com/qezawat-a/.agents`** (branch `main`, commit `fcc2b40`, 53 doc pages).
Contains three Bitunix skills:

| Skill | Contents |
|---|---|
| `skills/bitunix-debugging/SKILL.md` | the one referenced in the task — index of official doc page URLs only (164 lines, no parameter tables) |
| `skills/bitunix-official-docs/` | the real payload: `SKILL.md` (592 lines, signing + enums + endpoint index + error codes + WS guide + order units + liquidation) and `references/{market,account,position,tpsl,trade,websocket}.md` |
| `skills/bitunix-dev-fix/` | `BITUNIX_API_PARAMETERS.md`, `liquidation_mechanism.md`, `REVIEW_CHECKLIST.md`, code examples |

`bitunix-debugging` and `bitunix-official-docs` share an identical front-matter description and
the same "Generated from the official Bitunix documentation on 2026-11-23 · Source pages: 50"
header, so the naming in the task points at the URL index while the substance lives in
`bitunix-official-docs`. Both were used.

## Method

Rather than eyeballing prose, I ran their own pipeline and then checked my code mechanically:

1. `extract_params.py --discover …` against the live docs → 53 pages, 0 failures
   (`/tmp/qwenwork/endpoints.json`).
2. Instrumented `BitunixRest._request` to **record the actual wire params** each wrapper emits,
   then diffed those key sets against the extracted `request_params` + `required` flags.
3. `verify_params.py --scan <project>` — run too, but unusable as-is (see *Tooling issues*).

## Result: 22/22 endpoints match, 0 parameter mismatches

```
/api/v1/futures/account                           MATCH     1 sent param(s), all documented
/api/v1/futures/account/change_leverage           MATCH     3 sent param(s), all documented
/api/v1/futures/account/change_margin_mode         MATCH     3 sent param(s), all documented
/api/v1/futures/account/change_position_mode       MATCH     1 sent param(s), all documented
/api/v1/futures/account/get_leverage_margin_mode   MATCH     2 sent param(s), all documented
/api/v1/futures/account/position_mode              MATCH     0 sent param(s), all documented
/api/v1/futures/market/depth                       MATCH     2 sent param(s), all documented
/api/v1/futures/market/kline                       MATCH     5 sent param(s), all documented
/api/v1/futures/market/tickers                     MATCH     0 sent param(s), all documented
/api/v1/futures/market/trading_pairs               MATCH     0 sent param(s), all documented
/api/v1/futures/position/get_pending_positions     MATCH     1 sent param(s), all documented
/api/v1/futures/position/get_position_tiers         MATCH     1 sent param(s), all documented
/api/v1/futures/tpsl/cancel_order                  MATCH     2 sent param(s), all documented
/api/v1/futures/tpsl/get_pending_orders            MATCH     2 sent param(s), all documented
/api/v1/futures/tpsl/place_order                   MATCH    10 sent param(s), all documented
/api/v1/futures/tpsl/position/place_order          MATCH     6 sent param(s), all documented
/api/v1/futures/trade/cancel_orders                MATCH     2 sent param(s), all documented
/api/v1/futures/trade/flash_close_position         MATCH     1 sent param(s), all documented
/api/v1/futures/trade/get_order_detail             MATCH     2 sent param(s), all documented
/api/v1/futures/trade/get_pending_orders           MATCH     3 sent param(s), all documented
/api/v1/futures/trade/place_order                  MATCH    18 sent param(s), all documented
checked 22 endpoints · 0 mismatch(es)
```

(`/api/v1/futures/market/funding_rate/batch` reported NO-TABLE because their extractor parsed no
request params for that page — see tooling issue 3. The live call with `?symbols=` returns `code:0`.)

## Independently confirmed by the skill

| Claim in my code | Skill says |
|---|---|
| `marginMode` is `ISOLATION`/`CROSS`, not `ISOLATED` | "`marginMode` / `positionType` | `ISOLATION`, `CROSS`" |
| `tpStopType` is `MARK_PRICE`/`LAST_PRICE` | "`tpStopType` / `slStopType` | `MARK_PRICE`, `LAST_PRICE`" |
| REST path is `get_leverage_margin_mode` | explicitly warns "*not* `get_leverage_and_margin_mode`" |
| TP/SL lives under `/tpsl/`, not `/tp_sl/` | explicitly warns about exactly this |
| WS interval ≠ REST interval | "`1day`/`1week`/`1month` … differ from the REST values" |
| `depth`/`kline` channel names are wrong | "Subscribing to `depth` or `kline` silently yields nothing" |
| liquidation distance = `1/lev − MMR` | `Long = Entry × (1 − 1/Leverage + MMR)` ✓ identical algebra |
| leverage must be **tier-clamped** before the liq check | "*Leverage* = position leverage (**clamped to tier ceiling**)" ✓ validates my `applied_leverage` read-back |
| `liqPrice` from REST is an estimate | "`liqPrice` in position data is an estimate … may shift after partial fills" |
| stop must sit inside liquidation distance | their checklist: "**Stop distance check**: Stop must be inside liquidation distance" |
| `tpsl` auto-pushes; `FILLED` ≠ filled child order | verbatim in `references/websocket.md` |
| timestamp ms (REST) vs seconds (WS) | "milliseconds for REST, **seconds** for WebSocket `login`/`ping`" |

Bonus signal from their data: the docs' own **Change Log (2026-10-27)** records a *Get Kline —
missing candles fix and query parameter correction*. My `endTime` handling (exclusive end bound,
align to interval open time, closed candles only) matches that corrected behaviour.

## Changes I made as a result

1. **WS login signature order flipped to the bare form first.** `open_api_ws_sign.py` in the
   official demo *and* this skill both use `SHA256(nonce+timestamp+apiKey)` with no params string.
   The code previously tried the sorted-params form first. Both are still attempted; order changed
   so logs report the demo-correct variant.
2. **Added `unsubscribe()` and `switch_kline()`.** The docs require unsubscribing the old kline
   channel before subscribing a new interval. While testing this live I found my `subscribe()`
   only queued and never wrote to an already-connected socket, so the switch silently dropped the
   new channel. Fixed with a coalescing `_flush_subs()` (≤2 frames, inside the 5 msg/sec ceiling)
   and verified against production: `1min` stopped, `15min` streamed, `depth_book5` uninterrupted.

## Tooling issues in the skill repo (worth fixing upstream)

1. **`extract_params.py` creates a phantom endpoint.** `log/change_log.html` contains the prose
   *"Fixed a history query issue on Get Kline (`GET /api/v1/futures/market/kline`)"* — an example
   inside a changelog entry. The extractor parsed that as the page's own endpoint and emitted a
   second entry with `title: "Change Log"`, `path: /api/v1/futures/market/kline`, empty
   `request_params`. Any consumer that keys by path and takes the first hit silently gets an
   empty parameter set for kline. Fix: skip `log/` pages for path extraction, or prefer the entry
   whose `request_params` is non-empty.
2. **A broken link in `bitunix-debugging/SKILL.md`.** Under `# COMMON` it lists
   `…/futures/common_introduction.html`, which returns **404**. The working URL is
   `…/futures/common/introduction.html` (200, 47.6 KB).
3. **`extract_params.py` parses no request params for `get_funding_rate_batch`** even though that
   page documents `symbols`.
4. **`verify_params.py` produces unusable volume of false positives.** It matches any
   `.get(`/dict-literal in the tree against *every* endpoint, so Python locals were reported as
   "unknown params" (`pnl`, `by_sym`, `min_trade_volume`, `api_supported`), and it listed 18
   "missing required" params for `place_order` whose docs mark most as optional. It needs to bind
   a call site to one endpoint (by path string / SDK method name) and honour the Required column.

## Provenance note

The task also cited `github.com/qezawat-a/open-api` as "OFFICIAL OF BITUNIX EXCHANGE". It is a
**fork** of the official repo (API: `fork: true`, personal owner account, 0 stars, created
2026-09-27). The link embedded in the official docs is
**`github.com/BitunixOfficial/open-api`**, which is what I used for the signing/WS reference
implementations. Content of the two `Demo/Python` trees was compared and matched on the signing
functions, but the org repo is the one to trust for future updates.
