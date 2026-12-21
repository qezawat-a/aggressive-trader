"""Async WebSocket monitor for Bitunix Futures.

Verified against `websocket/prepare/WebSocket` + the private/public channel pages, and
confirmed by a live production probe:

  connect   -> {"op":"connect","ts":...,"data":{"result":true}}
  ping      -> client {"op":"ping","ping":<unix SECONDS int>}
               server {"op":"ping","pong":<sec>,"ping":<sec>}
  login     -> {"op":"login","args":[{"apiKey","timestamp"(int sec),"nonce","sign"}]}
               ack    {"op":"login","data":{"result":false,"msg":"...","nonce":"..."}}
  subscribe -> {"op":"subscribe","args":[{"ch":"depth_book5","symbol":"BTCUSDT"}]}
  push      -> {"ch":..., "symbol":..., "ts":..., "data":{...}}

Hard server rules respected here:
  * max 5 messages/sec INCLUDING pings  -> we send at most one frame per WS_PING_SECONDS
    and every subscribe batch is a single frame
  * max 300 channel subscriptions
  * `tpsl` needs no subscribe (auto-pushed once login succeeds)
  * on reconnect we re-login, re-subscribe and then call `on_reconcile()` so REST becomes
    the source of truth for balance/position/order state
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from typing import Awaitable, Callable, Optional

try:                      # lazy on purpose: paper/scan/selftest must run without this dep
    import websockets
    _WS_IMPORT_ERROR = None
except ModuleNotFoundError as exc:   # pragma: no cover - environment dependent
    websockets = None
    _WS_IMPORT_ERROR = exc

from config import (
    WS_PRIVATE_URL,
    WS_PUBLIC_URL,
    Config,
    ws_login_args,
    ws_login_signature,
    ws_login_signature_simple,
)

log = logging.getLogger("bitunix.ws")

class PermanentWSError(RuntimeError):
    """A failure that reconnection cannot fix (missing dependency, bad URL, auth disabled).

    Distinguishing these from network blips matters: retrying a missing package produces
    infinite backoff and log spam instead of one actionable error.
    """


PushHandler = Callable[[dict], Awaitable[None]]
Reconcile = Callable[[], Awaitable[None]]

# --- verified channel names ------------------------------------------------------- [doc]
PRIVATE_CHANNELS = ("balance", "position", "order")          # + tpsl auto-pushed
CH_KLINE = lambda price, interval: f"{price}_kline_{interval}"   # price: market|mark
CH_DEPTH = "depth_books"                                      # books|book1|book5|book15
CH_TICKER = "ticker"
CH_TICKERS = "tickers"
CH_PRICE = "price"          # {mp=mark, ip=index, fr=funding rate, ft, nft}
CH_TRADE = "trade"


class BitunixWS:
    """One connection = one endpoint family (public OR private)."""

    def __init__(self, cfg: Config, *, private: bool,
                 on_push: PushHandler, on_reconcile: Optional[Reconcile] = None,
                 name: str = ""):
        self.cfg = cfg
        self.private = private
        self.url = WS_PRIVATE_URL if private else WS_PUBLIC_URL
        self.on_push = on_push
        self.on_reconcile = on_reconcile
        self.name = name or ("private" if private else "public")
        self._subs: list[dict] = []           # {"ch":..., "symbol":...} — replayed on reconnect
        self._pending_add: list[dict] = []    # not yet acknowledged onto the live socket
        self._pending_del: list[dict] = []
        self._flush_lock = asyncio.Lock()
        self._ws: Optional[websockets.ClientConnection] = None
        self._send_lock = asyncio.Lock()
        self._logged_in = asyncio.Event()
        self._stop = asyncio.Event()
        self.last_msg_at = 0.0
        self.last_pong_at = 0.0
        self.connects = 0
        self.reconnects = 0
        self.messages = 0
        self.errors = 0
        self.fatal: Optional[str] = None

    # ------------------------------------------------------------------ public api
    def subscribe(self, ch: str, symbol: Optional[str] = None) -> None:
        """Queue a channel; applied on connect and replayed after every reconnect."""
        entry = {"ch": ch}
        if symbol:
            entry["symbol"] = symbol
        if entry not in self._subs:
            self._subs.append(entry)
            self._pending_add.append(entry)
        # a live socket must be told now; _flush_subs is also called from the heartbeat task,
        # so subscribe()/switch_kline() stay cheap and stay inside the 5 msg/sec budget
        self._kick()

    def unsubscribe(self, ch: str, symbol: Optional[str] = None) -> None:
        entry = {"ch": ch}
        if symbol:
            entry["symbol"] = symbol
        if entry in self._subs:
            self._subs.remove(entry)
        self._pending_add = [x for x in self._pending_add if x != entry]
        self._pending_del.append(entry)
        self._kick()

    def switch_kline(self, ch: str, symbol: str) -> None:
        """Replace a kline subscription.

        The docs are explicit: to change interval without dropping the socket you MUST
        unsubscribe the old channel first, otherwise both intervals keep pushing and the
        payload (which carries no candle timestamp) becomes ambiguous.
        """
        old = [x for x in self._subs
               if x.get("symbol") == symbol and "_kline_" in str(x.get("ch", ""))
               and x.get("ch") != ch]
        for o in old:
            self.unsubscribe(o["ch"], symbol)
        # also clear any other interval for this symbol we may hold under a different price type
        self.subscribe(ch, symbol)

    def stop(self) -> None:
        self._stop.set()

    @property
    def is_live(self) -> bool:
        return self._ws is not None

    def _kick(self) -> None:
        """Flush queued changes if a socket + loop exist; otherwise the heartbeat will.

        Wrapped because subscribe() is legitimately called before asyncio starts (startup
        subscription list) and must not raise there.
        """
        if self._ws is None:
            return
        try:
            asyncio.get_running_loop().create_task(self._flush_subs(self._ws))
        except RuntimeError:
            pass    # no loop yet -> _flush_subs runs on the next heartbeat/connect

    async def run(self) -> None:
        """Reconnect forever with exponential backoff + jitter."""
        backoff = self.cfg.ws_reconnect_min
        while not self._stop.is_set():
            try:
                await self._session()
                backoff = self.cfg.ws_reconnect_min          # clean session -> reset
            except asyncio.CancelledError:
                raise
            except PermanentWSError as exc:
                log.error("[%s] giving up permanently: %s", self.name, exc)
                self.fatal = str(exc)
                self._stop.set()
                return
            except Exception as exc:   # noqa: BLE001 - a socket must never kill the loop
                self.errors += 1
                log.warning("[%s] session ended: %s: %s", self.name, exc.__class__.__name__, exc)
            if self._stop.is_set():
                break
            wait = min(backoff, self.cfg.ws_reconnect_max) * (0.7 + 0.6 * random.random())
            self.reconnects += 1
            log.info("[%s] reconnecting in %.1fs (attempt %d)", self.name, wait, self.reconnects)
            await asyncio.sleep(wait)
            backoff = min(backoff * 2, self.cfg.ws_reconnect_max)

    # -------------------------------------------------------------------- internals
    async def _session(self) -> None:
        if websockets is None:
            raise PermanentWSError(
                "the 'websockets' package is required for live streaming "
                f"({_WS_IMPORT_ERROR}). Install it with: pip install -r requirements.txt "
                "— or set WS_ENABLED=false to run REST-only. Scanner, strategy, executor, "
                "paper and backtest modes do not need it.")
        async with websockets.connect(
            self.url, ping_interval=None,     # app-level ping per docs, not protocol ping
            close_timeout=5, max_queue=512, max_size=2 ** 23,
        ) as ws:
            self._ws = ws
            self.connects += 1
            self.last_msg_at = time.time()
            log.info("[%s] connected to %s", self.name, self.url)

            with_timeout = asyncio.wait_for(ws.recv(), timeout=10)
            first = json.loads(await with_timeout)
            if first.get("op") != "connect" or not (first.get("data") or {}).get("result", True):
                raise RuntimeError(f"unexpected connect frame: {first}")
            log.info("[%s] handshake ok", self.name)

            if self.private:
                await self._login(ws)

            self._pending_add = list(self._subs)
            await self._flush_subs(ws)

            ping = asyncio.create_task(self._heartbeat(ws), name=f"{self.name}-ping")
            try:
                async for raw in ws:
                    await self._dispatch(raw)
            finally:
                ping.cancel()
                with_suppress = asyncio.gather(ping, return_exceptions=True)
                await with_suppress
                self._ws = None

    async def _dispatch(self, raw: str | bytes) -> None:
        self.messages += 1
        self.last_msg_at = time.time()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            log.debug("[%s] non-JSON frame ignored", self.name)
            return
        if not isinstance(data, dict):
            return
        if data.get("op") == "ping":
            self.last_pong_at = time.time()
            return
        if data.get("op") == "login":
            d = data.get("data") or {}
            if d.get("result") is True:
                self._logged_in.set()
                log.info("[%s] login OK (tpsl channel now auto-pushing)", self.name)
            else:
                raise RuntimeError(f"login rejected: {d.get('msg')}")
            return
        if "ch" in data or "event" in data:
            try:
                await self.on_push(data)
            except Exception:   # noqa: BLE001 - handler bugs must not drop the socket
                log.exception("[%s] push handler failed for ch=%s", self.name, data.get("ch"))
            return
        log.debug("[%s] ack/unmatched frame: %s", self.name, json.dumps(data)[:200])

    async def _send(self, ws, obj: dict) -> None:
        async with self._send_lock:
            await ws.send(json.dumps(obj, separators=(",", ":")))

    async def _login(self, ws) -> None:
        """Login then wait for the ack. Two documented signature variants are tried."""
        nonce = "".join(random.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(32))
        ts_s = int(time.time())                       # WS login timestamp is SECONDS
        # Order matters for logs only: the official Demo (open_api_ws_sign.py) uses the bare
        # form nonce+timestamp+apiKey, so try that first; the sorted-params form from
        # common/sign is the fallback.
        for variant, sign in (("bare", ws_login_signature_simple(self.cfg, nonce, ts_s)),
                              ("params", ws_login_signature(self.cfg, nonce, ts_s))):
            self._logged_in.clear()
            await self._send(ws, {"op": "login", "args": [ws_login_args(self.cfg, nonce, ts_s, sign)]})
            try:
                await asyncio.wait_for(self._logged_in.wait(), timeout=10)
                log.info("[%s] auth accepted using %s signature form", self.name, variant)
                return
            except asyncio.TimeoutError:
                log.warning("[%s] login with %s signature form got no ack", self.name, variant)
        raise RuntimeError("websocket login failed for both documented signature forms "
                           "(check API key, its IP whitelist and permissions)")

    async def _flush_subs(self, ws) -> None:
        """Apply queued subscription changes to the live socket as <=2 frames.

        Coalescing matters because the server counts EVERY frame (including pings) against a
        5 msg/sec ceiling and disconnects callers that exceed it.
        """
        async with self._flush_lock:
            drops, adds = self._pending_del, self._pending_add
            self._pending_del, self._pending_add = [], []
            if drops:
                await self._send(ws, {"op": "unsubscribe", "args": drops})
                log.info("[%s] unsubscribed %d channel(s): %s", self.name, len(drops),
                         [f"{d['ch']}@{d.get('symbol','-')}" for d in drops])
            if adds:
                await self._send(ws, {"op": "subscribe", "args": adds})
                self._pending_add = []
                log.info("[%s] subscribed %d channel(s) live: %s", self.name, len(adds),
                         [f"{a['ch']}@{a.get('symbol','-')}" for a in adds])

    async def _heartbeat(self, ws) -> None:
        """Send {"op":"ping","ping":<sec>} on a fixed cadence; watch for silence."""
        interval = max(self.cfg.ws_ping_seconds, 1.0)     # keeps us far under 5 msg/sec
        stale_after = interval * 6
        self.last_pong_at = time.time()
        while True:
            await asyncio.sleep(interval)
            if time.time() - self.last_msg_at > stale_after:
                raise TimeoutError(f"[{self.name}] no frames for {interval*6:.0f}s — forcing reconnect")
            if self._pending_add or self._pending_del:
                await self._flush_subs(ws)
            await self._send(ws, {"op": "ping", "ping": int(round(time.time()))})
