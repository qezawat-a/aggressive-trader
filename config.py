"""Configuration + the ONLY places verified Bitunix enum literals are allowed to appear.

Every constant marked `# [doc]` comes verbatim from the official Bitunix Futures docs
(https://www.bitunix.com/api-docs/futures/). Do not "fix" them from intuition:
  * margin mode is ISOLATION (not "ISOLATED")
  * TP/SL trigger type is MARK_PRICE / LAST_PRICE
  * REST timestamp is milliseconds; WebSocket login timestamp is SECONDS
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

# --------------------------------------------------------------------------- [doc]
REST_BASE_URL = "https://fapi.bitunix.com"          # introduction: Primary Domain
WS_PUBLIC_URL = "wss://fapi.bitunix.com/public/"    # websocket/prepare/WebSocket
WS_PRIVATE_URL = "wss://fapi.bitunix.com/private/"  # websocket/prepare/WebSocket

# --- verified enum literals (single source of truth) ------------------------ [doc]
MARGIN_MODE = ("ISOLATION", "CROSS")
POSITION_MODE = ("ONE_WAY", "HEDGE")
ORDER_SIDE = ("BUY", "SELL")
ORDER_TYPE = ("LIMIT", "MARKET")
EFFECT = ("GTC", "IOC", "FOK", "POST_ONLY")
TRADE_SIDE = ("OPEN", "CLOSE")
STOP_TYPE = ("MARK_PRICE", "LAST_PRICE")          # NOT "MARK" / "LAST"
MARGIN_COIN = "USDT"

SYMBOL_STATUS = ("OPEN", "CANCEL_ONLY", "STOP")   # trading_pairs.symbolStatus
KLINE_TYPE = ("LAST_PRICE", "MARK_PRICE")         # market/kline .type

# REST kline interval strings (doc: 1m 5m 15m 30m 1h 2h 4h 6h 8h 12h 1d 3d 1w 1M)
REST_KLINE_INTERVALS = ("1m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d", "3d", "1w", "1M")
# WS kline channels use a DIFFERENT unit spelling (doc: market_kline_15min, not _15m)
WS_KLINE_SUFFIX = {
    "1m": "1min", "5m": "5min", "15m": "15min", "30m": "30min",
    "1h": "60min", "2h": "2h", "4h": "4h", "6h": "6h", "8h": "8h",
    "12h": "12h", "1d": "1day", "3d": "3day", "1w": "1week", "1M": "1month",
}

ORDER_STATUS = ("INIT", "NEW", "PART_FILLED", "CANCELED", "FILLED", "PART_FILLED_CANCELED")
OPEN_ORDER_STATUS = ("INIT", "NEW", "PART_FILLED")   # get_pending_orders .status filter

# Retryable rate-limit / transient codes (ErrorCode page)
CODE_RETRYABLE = {10001, 10005, 10006, 10009, 10011}
CODE_AUTH = {10003, 10004, 10007, 403}

# documented rate limits, requests per second per the per-endpoint "Rate Limit" line
RATE_LIMITS = {
    "market": 10,        # 10 req/sec/ip -> all market endpoints
    "position_tiers": 10,
    "account": 10,       # 10 req/sec/uid
    "pending_positions": 10,
    "place_order": 20,
    "pending_orders": 10,
    "cancel_orders": 10,
    "tpsl_place": 20,
    "flash_close": 5,
}


def _read_dotenv(path: str = ".env") -> None:
    """Minimal .env loader (KEY=VALUE, '#' comments) so python-dotenv is optional."""
    if not os.path.exists(path):
        here = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(here, path)
        if not os.path.exists(path):
            return
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v


@dataclass
class Config:
    # ---- credentials / safety ------------------------------------------------
    api_key: str = ""
    secret_key: str = ""
    dry_run: bool = True                     # DEFAULT SAFE: never POST an order

    # ---- scanner -------------------------------------------------------------
    margin_coin: str = MARGIN_COIN
    margin_mode: str = "ISOLATION"           # [doc] ISOLATION | CROSS (your app used CROSS)
    trade_buffer: float = 0.96               # ~96% of available margin; ~4% fee buffer
    min_taker_fee_rate: float = 0.0005       # taker fee assumption per side
    require_api_supported: bool = True
    max_symbols_to_scan: int = 120           # depth/kline budget guard
    top_volume_focus: int = 60               # rank by 24h quote volume, scan the top N

    # ---- polling loop --------------------------------------------------------
    poll_seconds: float = 20.0               # 15-30s window from the brief; >=60/s budget
    htf_interval: str = "15m"                # higher timeframe (trend)
    ltf_interval: str = "5m"                 # lower timeframe (trigger)
    kline_limit: int = 200                   # doc maximum

    # ---- strategy gates ------------------------------------------------------
    max_spread_bps: float = 12.0             # tight top-of-book spread
    min_bid_ask_notional_usdt: float = 1.0   # top-of-book liquidity (tiny balances)
    ema_fast: int = 9
    ema_slow: int = 21
    vwap_bars: int = 20                      # session window for rolling VWAP
    vol_ma_bars: int = 20
    vol_confirm_mult: float = 1.15           # 5m volume > 1.15 x MA
    reclaim_lookback: int = 6                # candles in the swing window
    reclaim_level: str = "close"             # "close" (standard) | "wick" (strict breakout)
    # --- stop/target sizing basis. The Bitunix app expresses TP/SL as a PERCENT OF MARGIN;
    #     price_pct = margin_pct / leverage, so 30% of margin at 200x is a 0.15% price move.
    stop_basis: str = "margin_pct"           # atr | margin_pct | price_pct
    sl_margin_pct: float = 30.0              # stop = 30% of the posted margin (app convention)
    sl_price_pct: float = 0.15               # used when stop_basis == price_pct
    tp_margin_pct: float = 42.0              # 42% of margin ~ 1.4x a 30% risk (rr_target)
    min_atr_pct: float = 0.0008              # absolute SL floor (8 bps) for near-dead markets
    sl_atr_mult: float = 1.6                 # SL distance = 1.6 x ATR (must be >= 1.0)
    rr_target: float = 1.4                   # TP = entry + 1.4 x risk
    liq_safety_fraction: float = 0.85        # clamp SL to <= 85% of the liquidation distance
                                             # (0.85 lets a 30%-of-margin stop through at 200x:
                                             #  30/200 = 0.15% price vs 0.20% liq = 75% of it)
    min_stop_ticks: float = 2.0              # stop must be >= this many price ticks from entry
    min_free_margin_usdt: float = 0.01       # below this, sizing is pointless
    leverage_cap: int = 0                   # >0 caps leverage (widens liquidation distance)

    # ---- websocket -----------------------------------------------------------
    ws_enabled: bool = True
    ws_ping_seconds: float = 4.0             # doc limit: 5 msgs/sec total
    ws_reconnect_min: float = 1.0
    ws_reconnect_max: float = 60.0
    ws_public_enabled: bool = True           # live depth/ticker for the armed symbol

    # ---- misc --------------------------------------------------------------
    telemetry_path: str = "trades.jsonl"
    log_level: str = "INFO"
    verbose: bool = False                # print every gate when a signal fires
    position_mode_pref: str = "ONE_WAY"  # ONE_WAY | HEDGE (verified enums)

    warnings: list = field(default_factory=list)

    # ------------------------------------------------------------------ factory
    @classmethod
    def from_env(cls) -> "Config":
        _read_dotenv()
        truthy = {"1", "true", "yes", "on"}
        cfg = cls(
            api_key=os.getenv("BITUNIX_API_KEY", "").strip(),
            secret_key=os.getenv("BITUNIX_SECRET_KEY", "").strip(),
            dry_run=os.getenv("DRY_RUN", "true").strip().lower() in truthy,
        )
        # numeric overrides (all optional)
        for env_name, attr, cast in (
            ("POLL_SECONDS", "poll_seconds", float),
            ("TRADE_BUFFER", "trade_buffer", float),
            ("MAX_SPREAD_BPS", "max_spread_bps", float),
            ("MIN_BID_ASK_NOTIONAL_USDT", "min_bid_ask_notional_usdt", float),
            ("SL_ATR_MULT", "sl_atr_mult", float),
            ("RR_TARGET", "rr_target", float),
            ("LIQ_SAFETY_FRACTION", "liq_safety_fraction", float),
            ("RECLAIM_LEVEL", "reclaim_level", str),
            ("MARGIN_MODE", "margin_mode", str),
            ("STOP_BASIS", "stop_basis", str),
            ("SL_MARGIN_PCT", "sl_margin_pct", float),
            ("SL_PRICE_PCT", "sl_price_pct", float),
            ("TP_MARGIN_PCT", "tp_margin_pct", float),
            ("RECLAIM_LOOKBACK", "reclaim_lookback", int),
            ("LEVERAGE_CAP", "leverage_cap", int),
            ("MIN_STOP_TICKS", "min_stop_ticks", float),
            ("MAX_SYMBOLS_TO_SCAN", "max_symbols_to_scan", int),
            ("TOP_VOLUME_FOCUS", "top_volume_focus", int),
            ("WS_PING_SECONDS", "ws_ping_seconds", float),
            ("MIN_FREE_MARGIN_USDT", "min_free_margin_usdt", float),
            ("LOG_LEVEL", "log_level", str),
            ("TELEMETRY_PATH", "telemetry_path", str),
        ):
            raw = os.getenv(env_name)
            if raw:
                try:
                    setattr(cfg, attr, cast(raw))
                except ValueError:
                    cfg.warnings.append(f"ignoring bad {env_name}={raw!r}")
        if os.getenv("WS_ENABLED", "true").strip().lower() not in truthy:
            cfg.ws_enabled = False
        if os.getenv("WS_PUBLIC_ENABLED", "true").strip().lower() not in truthy:
            cfg.ws_public_enabled = False
        return cfg

    # ----------------------------------------------------------------- validate
    def validate(self) -> None:
        if not self.dry_run and not (self.api_key and self.secret_key):
            raise SystemExit(
                "LIVE mode needs BITUNIX_API_KEY and BITUNIX_SECRET_KEY in .env "
                "(or set DRY_RUN=true to keep trading disabled)."
            )
        if not (0.5 <= self.trade_buffer <= 1.0):
            raise SystemExit("TRADE_BUFFER must be in [0.5, 1.0] (0.96 leaves the fee buffer).")
        if str(self.margin_mode).upper() not in MARGIN_MODE:
            raise SystemExit(f"MARGIN_MODE must be one of {MARGIN_MODE} (got {self.margin_mode!r})")
        if self.stop_basis not in ("atr", "margin_pct", "price_pct"):
            raise SystemExit("STOP_BASIS must be atr | margin_pct | price_pct")
        if not (0.0 < self.liq_safety_fraction < 1.0):
            raise SystemExit("LIQ_SAFETY_FRACTION must be strictly inside (0, 1).")
        if self.htf_interval not in REST_KLINE_INTERVALS or self.ltf_interval not in REST_KLINE_INTERVALS:
            raise SystemExit(f"interval must be one of {REST_KLINE_INTERVALS}")
        # documented floor: 15-30s poll window, and 10 req/s/IP on market data
        if self.poll_seconds < 15:
            self.warnings.append("POLL_SECONDS < 15 may trip the 10 req/sec/IP market limit.")
        if not self.dry_run:
            print("!! LIVE MODE ARMED — real orders will be sent with real funds. DRY_RUN=false")

    def mask(self) -> str:
        k = self.api_key
        shown = (k[:4] + "…" + k[-4:]) if len(k) > 8 else ("unset" if not k else "***")
        return f"api-key={shown} dry_run={self.dry_run} rest={REST_BASE_URL}"


def rest_headers(cfg: Config, nonce: str, timestamp_ms: str, query: str, body: str) -> dict:
    """Build the four mandatory signed headers + Content-Type.

    sign = SHA256(SHA256(nonce + timestamp + api-key + queryParams + body) + secretKey)
    """
    digest_input = nonce + timestamp_ms + cfg.api_key + query + body
    digest = _sha256_hex(digest_input)
    sign = _sha256_hex(digest + cfg.secret_key)
    return {
        "api-key": cfg.api_key,
        "nonce": nonce,                # < 64 chars or error 10010
        "timestamp": timestamp_ms,     # ms, within 60s of server or error 10011
        "sign": sign,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "language": "en-US",           # present in every official doc curl example
    }


def ws_login_args(cfg: Config, nonce: str, timestamp_s: int, sign: str) -> dict:
    """`args[0]` of {"op":"login", "args":[...]} — timestamp is an INT of SECONDS."""
    return {"apiKey": cfg.api_key, "timestamp": timestamp_s, "nonce": nonce, "sign": sign}


def _sha256_hex(s: str) -> str:
    import hashlib
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def ws_login_signature(cfg: Config, nonce: str, timestamp_s: int) -> str:
    """Websocket login signature — sorted-params variant.

    The login arg set is exactly {apiKey, nonce, timestamp}; sorted ascending by key and
    concatenated without separators -> "apiKey<>nonce<>timestamp<>", which is the `params`
    string in common/sign. The websocket/prepare page and the official Demo instead show the
    bare form (see ws_login_signature_simple); bitunix_ws tries the bare form FIRST because
    that is what the shipped reference implementation uses, and falls back to this one.
    """
    params = "".join(f"{k}{v}" for k, v in sorted({
        "apiKey": cfg.api_key,
        "nonce": nonce,
        "timestamp": timestamp_s,
    }.items()))
    digest = _sha256_hex(nonce + str(timestamp_s) + cfg.api_key + params)
    return _sha256_hex(digest + cfg.secret_key)


def ws_login_signature_simple(cfg: Config, nonce: str, timestamp_s: int) -> str:
    """Variant shown on the websocket/prepare/WebSocket page (Go + Python snippet):
    digest = SHA256(nonce + timestamp + apiKey); sign = SHA256(digest + secretKey)."""
    digest = _sha256_hex(nonce + str(timestamp_s) + cfg.api_key)
    return _sha256_hex(digest + cfg.secret_key)
