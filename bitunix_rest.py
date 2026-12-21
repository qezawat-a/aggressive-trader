"""REST client for Bitunix Futures — every path/param/enum taken from the verified docs.

Base: https://fapi.bitunix.com   (config.REST_BASE_URL)

Two things this file gets right that are easy to get wrong:
  1. A POST body is signed as a *spaceless* JSON string and then transmitted as those
     exact bytes — never re-serialised by requests (docs: "request body format must be
     identical to the signature string").
  2. Business failures come back as HTTP 200 with a non-zero `code`, so transport status
     is never a success test.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from typing import Any, Iterable, Optional

import requests

from config import (
    CODE_RETRYABLE,
    RATE_LIMITS,
    REST_BASE_URL,
    Config,
    rest_headers,
)

log = logging.getLogger("bitunix.rest")


class BitunixError(RuntimeError):
    """A non-zero `code` from the API. `.code` is the documented ErrorCode integer."""

    def __init__(self, code: int, msg: str, *, path: str = "", http: int = 200):
        super().__init__(f"[{code}] {msg} ({path} http={http})")
        self.code = code
        self.msg = msg
        self.path = path
        self.http = http

    @property
    def retryable(self) -> bool:
        return self.code in CODE_RETRYABLE


class _RateBudget:
    """Deadman switch so we never exceed a documented N req/sec bucket."""

    def __init__(self, per_second: float):
        self.interval = 1.0 / max(per_second, 0.1)
        self.next_ok = 0.0
        self.lock = threading.Lock()

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            if now < self.next_ok:
                time.sleep(self.next_ok - now)
                now = time.monotonic()
            self.next_ok = max(now, self.next_ok) + self.interval


class BitunixRest:
    """Thin, honest wrapper over the verified endpoints. Public GETs need no key."""

    def __init__(self, cfg: Config, timeout: float = 20.0):
        self.cfg = cfg
        self.timeout = timeout
        self.session = requests.Session()
        self._buckets = {
            name: _RateBudget(rate) for name, rate in RATE_LIMITS.items()
        }
        self._drift_ms: Optional[int] = None  # local clock offset vs server, learned on 10011

    # ---------------------------------------------------------------- transport
    @staticmethod
    def canonical_json(obj: dict) -> str:
        """The exact string that gets signed AND transmitted. Doc: 'remove all spaces',
        and 'the request body format must be identical to the signature string'."""
        return json.dumps({k: v for k, v in obj.items() if v is not None},
                          separators=(",", ":"), ensure_ascii=False)

    def preview_signed_post(self, path: str, body: dict) -> dict:
        """Return the EXACT signed headers + raw body for a POST, WITHOUT sending it.

        This is what DRY_RUN logs. Real nonce/timestamp/sign are generated, so the log is
        a faithful reproduction of the live request (it just expires in 60s, per error 10011).
        """
        body_str = self.canonical_json(body)
        headers = self._headers("", body_str)
        return {"method": "POST", "url": f"{REST_BASE_URL}{path}",
                "headers": headers, "raw_body": body_str}

    @staticmethod
    def _sorted_query(params: dict) -> tuple[str, str]:
        """Return (query_string_for_url, query_string_for_signature).

        Signature form is key+value concatenated with nothing between, ascending ASCII key
        order: {"uid":"200","id":1} -> "id1uid200".
        """
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        ordered = sorted(clean.items(), key=lambda kv: kv[0])
        url_q = "&".join(f"{k}={v}" for k, v in ordered)
        sign_q = "".join(f"{k}{v}" for k, v in ordered)
        return url_q, sign_q

    def _headers(self, query_for_sign: str, body_for_sign: str) -> dict:
        nonce = uuid.uuid4().hex                      # 32 chars, satisfies "nonce < 64"
        ts = str(int(time.time() * 1000) + (self._drift_ms or 0))
        if not self.cfg.api_key or not self.cfg.secret_key:
            # public endpoint: docs require no auth headers at all
            return {"Content-Type": "application/json", "Accept": "application/json",
                    "language": "en-US"}
        return rest_headers(self.cfg, nonce, ts, query_for_sign, body_for_sign)

    def _request(self, method: str, path: str, *, params: Optional[dict] = None,
                 body: Optional[dict] = None, bucket: str = "market",
                 signed: bool = True, retries: int = 3,
                 preview_only: bool = False) -> Any:
        url_q, sign_q = self._sorted_query(params or {})
        # spaceless body, signed and sent as the SAME string
        body_str = "" if body is None else self.canonical_json(body)
        full = (f"{path}?{url_q}" if url_q else path)
        if preview_only:          # DRY_RUN: build the real signed request, then stop
            return {"method": method, "url": f"{REST_BASE_URL}{full}",
                    "headers": self._headers(sign_q, body_str), "raw_body": body_str}
        need_auth = signed or bool(self.cfg.api_key)
        if need_auth and not (self.cfg.api_key and self.cfg.secret_key):
            raise BitunixError(401, "BITUNIX_API_KEY / BITUNIX_SECRET_KEY are required for "
                                    f"{path} — add them to .env", path=path)

        last: Optional[Exception] = None
        for attempt in range(retries + 1):
            self._buckets[bucket].wait()
            headers = self._headers(sign_q, body_str) if signed else {
                "Content-Type": "application/json", "Accept": "application/json", "language": "en-US"}
            try:
                resp = self.session.request(
                    method, f"{REST_BASE_URL}{full}", headers=headers,
                    data=body_str.encode("utf-8") if body_str else None,
                    timeout=self.timeout,
                )
            except requests.RequestException as exc:            # network layer
                last = exc
                log.warning("net error %s on %s (attempt %d)", exc.__class__.__name__, path, attempt)
                time.sleep(min(2 ** attempt, 8))
                continue

            if resp.status_code >= 400:
                last = BitunixError(resp.status_code, resp.text[:200], path=path,
                                    http=resp.status_code)
                log.warning("http %s on %s", resp.status_code, path)
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                    time.sleep(min(2 ** attempt, 8))
                    continue
                raise last

            try:
                payload = resp.json()
            except ValueError:
                raise BitunixError(-1, f"non-JSON body: {resp.text[:160]}", path=path,
                                   http=resp.status_code)

            code = payload.get("code")
            if code == 0:
                return payload.get("data")
            msg = str(payload.get("msg", ""))
            err = BitunixError(int(code) if code is not None else -1, msg, path=path,
                               http=resp.status_code)
            if err.code == 10011 and attempt < retries:
                # timestamp skew: relearn the offset from the server's own Date header
                self._learn_drift(resp)
                log.warning("code 10011 — clock drift corrected to %+d ms, retrying", self._drift_ms or 0)
                continue
            if err.retryable and attempt < retries:
                log.warning("retryable %s on %s — backing off", err.code, path)
                time.sleep(1.5 * (attempt + 1))
                continue
            raise err
        raise last if last else BitunixError(-1, "exhausted", path=path)

    def _learn_drift(self, resp: "requests.Response") -> None:
        try:
            from email.utils import parsedate_to_datetime
            server = parsedate_to_datetime(resp.headers.get("Date", ""))
            self._drift_ms = int((server.timestamp() - time.time()) * 1000)
        except Exception:
            self._drift_ms = 0

    # ------------------------------------------------------- 2. market (public)
    def trading_pairs(self, symbols: Optional[Iterable[str]] = None) -> list[dict]:
        """GET /api/v1/futures/market/trading_pairs  (10 req/sec/ip)"""
        return self._request(
            "GET", "/api/v1/futures/market/trading_pairs",
            params={"symbols": ",".join(symbols)} if symbols else None, signed=False,
        ) or []

    def tickers(self, symbols: Optional[Iterable[str]] = None) -> list[dict]:
        """GET /api/v1/futures/market/tickers  (10 req/sec/ip)"""
        return self._request(
            "GET", "/api/v1/futures/market/tickers",
            params={"symbols": ",".join(symbols)} if symbols else None, signed=False,
        ) or []

    def kline(self, symbol: str, interval: str, limit: int = 100,
              end_time: Optional[int] = None, ktype: str = "LAST_PRICE") -> list[dict]:
        """GET /api/v1/futures/market/kline

        interval ∈ 1m 5m 15m 30m 1h 2h 4h 6h 8h 12h 1d 3d 1w 1M ; limit max 200.
        Returns ONLY closed candles (the forming candle is excluded), newest-first.
        """
        if limit > 200:
            limit = 200
        data = self._request("GET", "/api/v1/futures/market/kline", params={
            "symbol": symbol, "interval": interval, "limit": limit,
            "endTime": end_time, "type": ktype,
        }, signed=False) or []
        # docs example shows newest-first; normalise to chronological ascending
        def t(c):  # `time` is documented int64 but arrives as a string in production
            try:
                return int(c.get("time", 0))
            except (TypeError, ValueError):
                return 0
        return sorted(data, key=t)

    def depth(self, symbol: str, limit: str = "15") -> dict:
        """GET /api/v1/futures/market/depth  (limit ∈ 1/5/15/50/max)"""
        return self._request("GET", "/api/v1/futures/market/depth",
                             params={"symbol": symbol, "limit": limit}, signed=False) or {}

    def funding_rate_batch(self, symbols: Iterable[str]) -> list[dict]:
        """GET /api/v1/futures/market/funding_rate/batch"""
        return self._request("GET", "/api/v1/futures/market/funding_rate/batch",
                             params={"symbols": ",".join(symbols)}, signed=False) or []

    # ------------------------------------------- 3. account / margin / tiers
    def position_tiers(self, symbol: str) -> list[dict]:
        """GET /api/v1/futures/position/get_position_tiers  (public, 10 req/sec/ip)

        -> [{symbol, level, startValue, endValue, leverage, maintenanceMarginRate}]
        """
        # live-probed: this one answers without auth headers
        return self._request("GET", "/api/v1/futures/position/get_position_tiers",
                             params={"symbol": symbol}, signed=False) or []

    def single_account(self, margin_coin: str = "USDT") -> list[dict]:
        """GET /api/v1/futures/account?marginCoin=USDT  -> data is a LIST."""
        return self._request("GET", "/api/v1/futures/account",
                             params={"marginCoin": margin_coin}, bucket="account") or []

    def position_mode(self) -> str:
        """GET /api/v1/futures/account/position_mode -> ONE_WAY | HEDGE"""
        data = self._request("GET", "/api/v1/futures/account/position_mode", bucket="account") or {}
        return str(data.get("positionMode", ""))

    def change_position_mode(self, position_mode: str) -> Any:
        """POST /api/v1/futures/account/change_position_mode (fails if positions/orders open)"""
        return self._request("POST", "/api/v1/futures/account/change_position_mode",
                             body={"positionMode": position_mode}, bucket="account")

    def change_margin_mode(self, symbol: str, margin_mode: str = "ISOLATION",
                           margin_coin: str = "USDT", preview_only: bool = False) -> Any:
        """POST /api/v1/futures/account/change_margin_mode

        Enum is ISOLATION / CROSS — "ISOLATED" is NOT accepted.
        Cannot be used while the user has an open position or order.
        """
        return self._request("POST", "/api/v1/futures/account/change_margin_mode",
                             body={"marginMode": margin_mode, "symbol": symbol,
                                   "marginCoin": margin_coin}, bucket="account",
                             preview_only=preview_only)

    def change_leverage(self, symbol: str, leverage: int, margin_coin: str = "USDT",
                        preview_only: bool = False) -> Any:
        """POST /api/v1/futures/account/change_leverage — leverage is an INT."""
        return self._request("POST", "/api/v1/futures/account/change_leverage",
                             body={"symbol": symbol, "leverage": int(leverage),
                                   "marginCoin": margin_coin}, bucket="account",
                             preview_only=preview_only)

    def leverage_margin_mode(self, symbol: str, margin_coin: str = "USDT") -> dict:
        """GET /api/v1/futures/account/get_leverage_margin_mode"""
        return self._request("GET", "/api/v1/futures/account/get_leverage_margin_mode",
                             params={"symbol": symbol, "marginCoin": margin_coin},
                             bucket="account") or {}

    # ------------------------------------------------------- 4. position / orders
    def pending_positions(self, symbol: Optional[str] = None) -> list[dict]:
        """GET /api/v1/futures/position/get_pending_positions -> incl. liqPrice, side, qty"""
        return self._request("GET", "/api/v1/futures/position/get_pending_positions",
                             params={"symbol": symbol} if symbol else None,
                             bucket="pending_positions") or []

    def place_order(self, *, symbol: str, side: str, order_type: str, qty: str,
                    price: Optional[str] = None, trade_side: Optional[str] = None,
                    position_id: Optional[str] = None, effect: Optional[str] = None,
                    reduce_only: bool = False, client_id: Optional[str] = None,
                    tp_price: Optional[str] = None, tp_stop_type: Optional[str] = None,
                    tp_order_type: Optional[str] = None, tp_order_price: Optional[str] = None,
                    sl_price: Optional[str] = None, sl_stop_type: Optional[str] = None,
                    sl_order_type: Optional[str] = None, sl_order_price: Optional[str] = None,
                    preview_only: bool = False,
                    ) -> dict:
        """POST /api/v1/futures/trade/place_order  (20 req/sec/uid)

        Only keys with values are sent; the transmitted bytes are the signed bytes.
        `tradeSide` is required ONLY in HEDGE mode; `price` ONLY for LIMIT.
        """
        return self._request("POST", "/api/v1/futures/trade/place_order",
                             body=build_place_order_body(
                                 symbol=symbol, side=side, order_type=order_type, qty=qty,
                                 price=price, trade_side=trade_side, position_id=position_id,
                                 effect=effect, reduce_only=reduce_only, client_id=client_id,
                                 tp_price=tp_price, tp_stop_type=tp_stop_type,
                                 tp_order_type=tp_order_type, tp_order_price=tp_order_price,
                                 sl_price=sl_price, sl_stop_type=sl_stop_type,
                                 sl_order_type=sl_order_type, sl_order_price=sl_order_price),
                             bucket="place_order", preview_only=preview_only) or {}

    def pending_orders(self, symbol: Optional[str] = None, status: str = "NEW",
                       limit: int = 100) -> dict:
        """GET /api/v1/futures/trade/get_pending_orders -> {orderList:[...], total:n}"""
        return self._request("GET", "/api/v1/futures/trade/get_pending_orders", params={
            "symbol": symbol, "status": status, "limit": min(int(limit), 100),
        }, bucket="pending_orders") or {}

    def order_detail(self, order_id: Optional[str] = None,
                     client_id: Optional[str] = None) -> dict:
        """GET /api/v1/futures/trade/get_order_detail — at least one id is required."""
        if not (order_id or client_id):
            raise ValueError("order_detail needs orderId or clientId")
        return self._request("GET", "/api/v1/futures/trade/get_order_detail",
                             params={"orderId": order_id, "clientId": client_id},
                             bucket="pending_orders") or {}

    def cancel_orders(self, symbol: str, order_ids: list[str]) -> dict:
        """POST /api/v1/futures/trade/cancel_orders {symbol, orderList:[{orderId}]}"""
        return self._request("POST", "/api/v1/futures/trade/cancel_orders", body={
            "symbol": symbol, "orderList": [{"orderId": oid} for oid in order_ids],
        }, bucket="cancel_orders") or {}

    def flash_close_position(self, position_id: str, preview_only: bool = False) -> dict:
        """POST /api/v1/futures/trade/flash_close_position {positionId} (5 req/sec/uid)"""
        return self._request("POST", "/api/v1/futures/trade/flash_close_position",
                             body={"positionId": position_id}, bucket="flash_close",
                             preview_only=preview_only) or {}

    # -------------------------------------------------------------- TP/SL
    def place_position_tp_sl(self, *, symbol: str, position_id: str,
                             tp_price: Optional[str] = None, tp_stop_type: str = "MARK_PRICE",
                             sl_price: Optional[str] = None,
                             sl_stop_type: str = "MARK_PRICE",
                             preview_only: bool = False) -> dict:
        """POST /api/v1/futures/tpsl/position/place_order  (method: position TP/SL)

        One Position TP/SL order per position; closes at market on trigger.
        """
        return self._request("POST", "/api/v1/futures/tpsl/position/place_order", body={
            "symbol": symbol, "positionId": position_id,
            "tpPrice": tp_price, "tpStopType": tp_stop_type if tp_price else None,
            "slPrice": sl_price, "slStopType": sl_stop_type if sl_price else None,
        }, bucket="tpsl_place", preview_only=preview_only) or {}

    def place_tp_sl(self, *, symbol: str, position_id: str, tp_price: Optional[str] = None,
                    tp_stop_type: str = "MARK_PRICE", sl_price: Optional[str] = None,
                    sl_stop_type: str = "MARK_PRICE", tp_qty: Optional[str] = None,
                    sl_qty: Optional[str] = None, tp_order_type: str = "MARKET",
                    sl_order_type: str = "MARKET") -> dict:
        """POST /api/v1/futures/tpsl/place_order"""
        return self._request("POST", "/api/v1/futures/tpsl/place_order", body={
            "symbol": symbol, "positionId": position_id,
            "tpPrice": tp_price, "tpStopType": tp_stop_type if tp_price else None,
            "tpOrderType": tp_order_type if tp_price else None,
            "tpQty": tp_qty,
            "slPrice": sl_price, "slStopType": sl_stop_type if sl_price else None,
            "slOrderType": sl_order_type if sl_price else None,
            "slQty": sl_qty,
        }, bucket="tpsl_place") or {}

    def pending_tp_sl_orders(self, symbol: Optional[str] = None,
                             position_id: Optional[str] = None) -> list[dict]:
        """GET /api/v1/futures/tpsl/get_pending_orders"""
        return self._request("GET", "/api/v1/futures/tpsl/get_pending_orders",
                             params={"symbol": symbol, "positionId": position_id},
                             bucket="pending_orders") or []

    def cancel_tp_sl(self, symbol: str, order_id: str) -> dict:
        """POST /api/v1/futures/tpsl/cancel_order {symbol, orderId}"""
        return self._request("POST", "/api/v1/futures/tpsl/cancel_order",
                             body={"symbol": symbol, "orderId": order_id},
                             bucket="tpsl_place") or {}

    # ------------------------------------------------------------ health probe
    def server_time_ms(self) -> int:
        """No dedicated time endpoint is documented; use the account-free market call
        and take the local clock (used only for the drift report)."""
        return int(time.time() * 1000)

    def ping(self) -> bool:
        try:
            self._request("GET", "/api/v1/futures/market/tickers", params={"symbols": "BTCUSDT"},
                          signed=False)
            return True
        except Exception as exc:   # noqa: BLE001 - probe only
            log.warning("ping failed: %s", exc)
            return False


def build_place_order_body(*, symbol: str, side: str, order_type: str, qty: str,
                           price: Optional[str] = None, trade_side: Optional[str] = None,
                           position_id: Optional[str] = None, effect: Optional[str] = None,
                           reduce_only: bool = False, client_id: Optional[str] = None,
                           tp_price: Optional[str] = None, tp_stop_type: Optional[str] = None,
                           tp_order_type: Optional[str] = None,
                           tp_order_price: Optional[str] = None,
                           sl_price: Optional[str] = None, sl_stop_type: Optional[str] = None,
                           sl_order_type: Optional[str] = None,
                           sl_order_price: Optional[str] = None) -> dict:
    """Map python kwargs -> the EXACT documented camelCase wire keys.

    Single source of truth so tests and the live client can never drift apart.
    Verified against futures/trade/place_order.
    """
    return {
        "symbol": symbol, "side": side, "orderType": order_type, "qty": qty,
        "price": price,                              # required iff orderType == LIMIT
        "tradeSide": trade_side,                     # required iff position mode == HEDGE
        "positionId": position_id,                   # required iff tradeSide == CLOSE
        "effect": effect,                            # required iff orderType == LIMIT
        "reduceOnly": reduce_only or None,
        "clientId": client_id,
        "tpPrice": tp_price, "tpStopType": tp_stop_type,
        "tpOrderType": tp_order_type, "tpOrderPrice": tp_order_price,
        "slPrice": sl_price, "slStopType": sl_stop_type,
        "slOrderType": sl_order_type, "slOrderPrice": sl_order_price,
    }


def to_float(v: Any, default: float = 0.0) -> float:
    """Every numeric field in this API is a *string*."""
    try:
        if v in (None, "", "null"):
            return default
        return float(v)
    except (TypeError, ValueError):
        return default
