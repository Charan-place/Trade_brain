"""Settings from .env (keys are matched case-insensitively) + process environment.

Secrets are never printed: Settings.__repr__ masks them.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# NOTE: these two URLs come from memory of Upstox's public docs layout and could NOT be verified from the
# build sandbox (egress blocked). `tbrain instruments` tries them in order and reports clearly if both fail;
# override with TBRAIN_INSTRUMENT_URLS (comma separated) if Upstox's docs list different ones.
DEFAULT_INSTRUMENT_URLS = (
    "https://assets.upstox.com/market-quote/instruments/exchange/complete.json.gz",
    "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz",
    "https://assets.upstox.com/market-quote/instruments/exchange/BSE.json.gz",
)

# (underlying_symbol in the instrument file, derivatives segment). Index keys are read from the
# instrument file's `underlying_key` field, not hardcoded. Override: TBRAIN_UNDERLYINGS=NIFTY:NSE_FO,SENSEX:BSE_FO
DEFAULT_UNDERLYINGS = (("NIFTY", "NSE_FO"), ("SENSEX", "BSE_FO"))


def _parse_underlyings(raw: str) -> tuple[tuple[str, str], ...]:
    out = []
    for part in raw.split(","):
        if ":" in part:
            sym, seg = part.split(":", 1)
            out.append((sym.strip().upper(), seg.strip().upper()))
    return tuple(out)


ENV_PREFIXES = ("UPSTOX_", "TBRAIN_", "MONGODB_", "GOOGLE_", "GROWW_")


def load_env(path: Path | None = None) -> dict[str, str]:
    path = path or (ROOT / ".env")
    env: dict[str, str] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip().upper()] = v.strip().strip('"').strip("'")
    for k, v in os.environ.items():
        if k.upper().startswith(ENV_PREFIXES):
            env[k.upper()] = v
    return env


def _int(env: dict[str, str], key: str, default: int) -> int:
    try:
        return int(env.get(key, default))
    except ValueError:
        return default


def _real_broker(e: dict) -> str:
    v = (e.get("TBRAIN_REAL_BROKER", "") or "groww").strip().lower()
    if v not in ("groww", "upstox"):
        raise RuntimeError("TBRAIN_REAL_BROKER must be groww or upstox")
    return v


def _pct(e: dict, name: str, default: float, lo: float, hi: float) -> float:
    raw = (e.get(name, "") or "").strip()
    try:
        v = float(raw) if raw else default
    except ValueError:
        raise RuntimeError(f"{name} must be a number") from None
    if not lo <= v <= hi:
        raise RuntimeError(f"{name} must be between {lo:g} and {hi:g}")
    return v


def _market_protection(e: dict) -> int:
    v = int(_pct(e, "UPSTOX_MARKET_PROTECTION", -1, -1, 25))
    if v == 0:
        raise RuntimeError("UPSTOX_MARKET_PROTECTION=0 is refused by the exchange for API market orders; use -1 or 1-25")
    return v


def _order_server_cert(e: dict) -> str:
    """The order server's pinned certificate: TBRAIN_ORDER_SERVER_CERT (PEM, newlines may be written as \\n) or,
    on a VM, TBRAIN_ORDER_SERVER_CERT_FILE (path to the PEM file)."""
    pem = e.get("TBRAIN_ORDER_SERVER_CERT", "").replace("\\n", "\n")
    path = e.get("TBRAIN_ORDER_SERVER_CERT_FILE", "").strip()
    if not pem and path:
        pem = Path(path).read_text(encoding="utf-8")
    return pem


@dataclass
class Settings:
    api_key: str = field(default="", repr=False)
    api_secret: str = field(default="", repr=False)
    redirect_uri: str = "http://localhost:5000/upstox_redirect"
    data_dir: Path = ROOT / "data"
    secrets_dir: Path = ROOT / ".secrets"
    instrument_urls: tuple[str, ...] = DEFAULT_INSTRUMENT_URLS
    underlyings: tuple[tuple[str, str], ...] = DEFAULT_UNDERLYINGS
    vix_key: str = "NSE_INDEX|India VIX"  # key format unverified; `tbrain probe` shows whether it ticks
    n_strikes: int = 10
    n_expiries: int = 2
    chain_poll_s: int = 60
    flush_s: int = 30
    stale_s: int = 30
    max_keys: int = 1000  # well under Upstox 'full' limits (docs: 2,000 individual / 1,500 combined)
    tls_verify: bool = True
    # Risk-free rate for Black-76 discounting. PLACEHOLDER (not sourced) - for short-dated options its effect on IV
    # is tiny because the forward comes from put-call parity. Set TBRAIN_RISK_FREE to a current T-bill yield.
    risk_free: float = 0.065
    # Signal engine (signal-only). Costs are a PLACEHOLDER estimate: set your broker's real round-trip cost per lot.
    signal_min_score: int = 5
    cost_per_lot_inr: float = 40.0
    risk_per_trade_inr: float = 0.0
    require_vwap: bool = True
    trend_k: float | None = 1.5
    loss_pause_n: int = 0
    regime_gate: bool = False
    premium_stop: bool = False
    fut_oi_fresh: bool = False
    # v2.2 session rules (defaults; the dashboard switches override allow_afternoon / dd_stop at runtime)
    afternoon_cutoff: str = "12:00"     # "off" = no cutoff
    allow_afternoon: bool = False
    dd_stop: bool = True
    dd_peak_r: float = 2.0
    dd_giveback_r: float = 2.0
    # Execution (paper always; real only for the owner, when switched on + connected + funded)
    real_daily_loss_cap: float = 1000.0
    real_loss_cap_max: float = 1000.0
    real_lots: int = 1
    real_max_open: int = 2
    real_max_orders: int = 20
    real_confirm_each: bool = True
    real_max_price_gap_pct: float = 1.0
    real_safety_stop_r: float = 2.0
    real_entry_timeout_s: float = 20.0
    # Which broker takes real orders: "groww" (static-IP order server below) or "upstox" (the same Upstox login as
    # the market data; free API; orders accepted only from the static IP registered on the Upstox app).
    real_broker: str = "groww"
    real_stop_limit_buffer_pct: float = 0.0   # upstox: stop-limit room below the trigger in % (0 = one tick)
    upstox_market_protection: int = -1        # upstox: MARKET exits' price protection (-1 = automatic, 1-25 = %)
    upstox_static_ip: str = ""                # upstox: this server's IP; Connect checks it is registered on the app
    # Static-IP order server (Phase 2). Empty URL = no real broker (real leg is skipped, paper still runs).
    order_server_url: str = ""
    order_server_token: str = field(default="", repr=False)
    order_server_cert: str = field(default="", repr=False)
    # Storage (optional): MongoDB keeps calls, shadows, minute features and sessions for training. Empty = off.
    mongodb_uri: str = field(default="", repr=False)
    mongodb_db: str = "tbrain"
    # Hosted web app (optional): Google sign-in + per-user Upstox connect.
    public_url: str = ""
    google_client_id: str = field(default="", repr=False)
    google_client_secret: str = field(default="", repr=False)
    allowed_emails: tuple[str, ...] = ()
    owner_email: str = ""
    session_secret: str = field(default="", repr=False)
    encryption_key: str = field(default="", repr=False)
    private_owner: bool = False

    def require_private_owner(self) -> None:
        if not self.owner_email or "@" not in self.owner_email or self.allowed_emails != (self.owner_email,):
            raise RuntimeError("Set TBRAIN_OWNER_EMAIL and TBRAIN_ALLOWED_EMAILS to the same single email")
        self.private_owner = True

    def order_broker(self, timeout: float = 10.0, token_provider=None):
        """The real-money broker: UpstoxBroker (TBRAIN_REAL_BROKER=upstox) or RemoteBroker for the static-IP Groww
        order server; None when Groww is selected but its order server is not configured.

        token_provider() -> today's Upstox token (hosted: the token store); defaults to the local .secrets file."""
        if self.real_broker == "upstox":
            from tbrain.brokers.upstox.orders import UpstoxBroker
            if token_provider is None:
                from tbrain.brokers.upstox import auth

                def token_provider():
                    return auth.get_token(self) or ""
            return UpstoxBroker(token_provider, timeout=timeout, stop_limit_buffer_pct=self.real_stop_limit_buffer_pct,
                                market_protection=self.upstox_market_protection, expected_ip=self.upstox_static_ip)
        if not (self.order_server_url and self.order_server_token):
            return None
        from tbrain.brokers.remote import RemoteBroker
        return RemoteBroker(self.order_server_url, self.order_server_token, self.order_server_cert or None, timeout=timeout)

    def cutoff_time(self):
        """afternoon_cutoff as a datetime.time, or None when switched off."""
        from datetime import time as dtime
        v = (self.afternoon_cutoff or "").strip().lower()
        if v in ("", "off", "none"):
            return None
        h, m = v.split(":")
        return dtime(int(h), int(m))

    @classmethod
    def load(cls) -> "Settings":
        e = load_env()
        urls = tuple(u.strip() for u in e.get("TBRAIN_INSTRUMENT_URLS", "").split(",") if u.strip())
        return cls(
            api_key=e.get("UPSTOX_API_KEY", ""),
            api_secret=e.get("UPSTOX_API_SECRET", ""),
            redirect_uri=e.get("UPSTOX_REDIRECT_URI", cls.redirect_uri),
            instrument_urls=urls or DEFAULT_INSTRUMENT_URLS,
            underlyings=_parse_underlyings(e.get("TBRAIN_UNDERLYINGS", "")) or DEFAULT_UNDERLYINGS,
            n_strikes=_int(e, "TBRAIN_N_STRIKES", 10),
            n_expiries=_int(e, "TBRAIN_N_EXPIRIES", 2),
            chain_poll_s=_int(e, "TBRAIN_CHAIN_POLL_S", 60),
            flush_s=_int(e, "TBRAIN_FLUSH_S", 30),
            stale_s=_int(e, "TBRAIN_STALE_S", 30),
            tls_verify=e.get("TBRAIN_TLS_VERIFY", "1") not in ("0", "false", "False"),
            risk_free=float(e.get("TBRAIN_RISK_FREE", 0.065)),
            signal_min_score=_int(e, "TBRAIN_SIGNAL_MIN_SCORE", 5),
            cost_per_lot_inr=float(e.get("TBRAIN_COST_PER_LOT", 40.0)),
            risk_per_trade_inr=float(e.get("TBRAIN_RISK_PER_TRADE", 0.0)),
            require_vwap=e.get("TBRAIN_REQUIRE_VWAP", "1") not in ("0", "false", "False", "off"),
            trend_k=None if e.get("TBRAIN_TREND_K", "1.5").lower() in ("off", "none", "") else float(e.get("TBRAIN_TREND_K", "1.5")),
            loss_pause_n=_int(e, "TBRAIN_LOSS_PAUSE_N", 0),
            regime_gate=e.get("TBRAIN_REGIME_GATE", "0") in ("1", "true", "True", "on"),
            premium_stop=e.get("TBRAIN_PREMIUM_STOP", "0") in ("1", "true", "True", "on"),
            fut_oi_fresh=e.get("TBRAIN_FUT_OI_FRESH", "0") in ("1", "true", "True", "on"),
            afternoon_cutoff=e.get("TBRAIN_AFTERNOON_CUTOFF", "12:00").strip() or "12:00",
            allow_afternoon=e.get("TBRAIN_ALLOW_AFTERNOON", "0") in ("1", "true", "True", "on"),
            dd_stop=e.get("TBRAIN_DD_STOP", "1") not in ("0", "false", "False", "off"),
            dd_peak_r=float(e.get("TBRAIN_DD_PEAK_R", 2.0)),
            dd_giveback_r=float(e.get("TBRAIN_DD_GIVEBACK_R", 2.0)),
            real_daily_loss_cap=float(e.get("TBRAIN_REAL_DAILY_LOSS_CAP", 1000)),
            real_loss_cap_max=float(e.get("TBRAIN_REAL_DAILY_LOSS_CAP_MAX", 1000)),
            real_lots=max(1, _int(e, "TBRAIN_REAL_LOTS", 1)),
            real_max_open=max(1, _int(e, "TBRAIN_REAL_MAX_OPEN", 2)),
            real_max_orders=max(1, _int(e, "TBRAIN_REAL_MAX_ORDERS", 20)),
            real_confirm_each=e.get("TBRAIN_REAL_CONFIRM_EACH", "1") not in ("0", "false", "False", "off"),
            real_max_price_gap_pct=float(e.get("TBRAIN_REAL_MAX_PRICE_GAP_PCT", 1.0)),
            real_safety_stop_r=float(e.get("TBRAIN_REAL_SAFETY_STOP_R", 2.0)),
            real_entry_timeout_s=float(e.get("TBRAIN_REAL_ENTRY_TIMEOUT_S", 20)),
            real_broker=_real_broker(e),
            real_stop_limit_buffer_pct=_pct(e, "TBRAIN_REAL_STOP_LIMIT_BUFFER_PCT", 0.0, 0, 20),
            upstox_market_protection=_market_protection(e),
            upstox_static_ip=e.get("UPSTOX_STATIC_IP", "").strip(),
            order_server_url=e.get("TBRAIN_ORDER_SERVER_URL", "").rstrip("/"),
            order_server_token=e.get("TBRAIN_ORDER_SERVER_TOKEN", ""),
            order_server_cert=_order_server_cert(e),
            data_dir=Path(e["TBRAIN_DATA_DIR"]) if e.get("TBRAIN_DATA_DIR") else cls.data_dir,
            secrets_dir=Path(e["TBRAIN_SECRETS_DIR"]) if e.get("TBRAIN_SECRETS_DIR") else cls.secrets_dir,
            mongodb_uri=e.get("MONGODB_URI", ""),
            mongodb_db=e.get("MONGODB_DB", "tbrain") or "tbrain",
            public_url=e.get("TBRAIN_PUBLIC_URL", "").rstrip("/"),
            google_client_id=e.get("GOOGLE_CLIENT_ID", ""),
            google_client_secret=e.get("GOOGLE_CLIENT_SECRET", ""),
            allowed_emails=tuple(x.strip().lower() for x in e.get("TBRAIN_ALLOWED_EMAILS", "").split(",") if x.strip()),
            owner_email=(e.get("TBRAIN_OWNER_EMAIL", "") or e.get("TBRAIN_ALLOWED_EMAILS", "").split(",")[0]).strip().lower(),
            session_secret=e.get("TBRAIN_SESSION_SECRET", ""),
            encryption_key=e.get("TBRAIN_ENCRYPTION_KEY", ""),
            private_owner=e.get("TBRAIN_PRIVATE_OWNER", "") == "1",
        )

    def require_app_credentials(self) -> None:
        missing = [n for n, v in (("UPSTOX_API_KEY", self.api_key), ("UPSTOX_API_SECRET", self.api_secret)) if not v]
        if missing:
            raise RuntimeError(f"Missing in .env: {', '.join(missing)}")
