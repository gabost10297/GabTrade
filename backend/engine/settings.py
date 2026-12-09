import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .models import FeedMode, TimeframeType


def get_backend_root() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))


def get_resource_path(relative_path: str) -> Path:
    return get_backend_root() / relative_path


def _parse_bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _parse_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


@dataclass(frozen=True, slots=True)
class EmailSettings:
    enabled: bool = False
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 465
    smtp_user: str = ""
    smtp_app_password: str = ""
    email_to: str = ""
    max_per_day: int = 20
    notify_close: bool = False

    def __repr__(self) -> str:
        masked = "***" if self.smtp_app_password else ""
        return (
            f"EmailSettings(enabled={self.enabled}, smtp_host={self.smtp_host!r}, "
            f"smtp_port={self.smtp_port}, smtp_user={self.smtp_user!r}, "
            f"smtp_app_password={masked!r}, email_to={self.email_to!r}, "
            f"max_per_day={self.max_per_day}, notify_close={self.notify_close})"
        )

    @property
    def recipient(self) -> str:
        return self.email_to.strip() or self.smtp_user.strip()

    @property
    def is_configured(self) -> bool:
        return bool(
            self.smtp_host.strip()
            and self.smtp_port in (465, 587)
            and self.smtp_user.strip()
            and self.smtp_app_password.strip()
            and self.recipient
        )


def load_email_settings() -> EmailSettings:
    smtp_user = os.getenv("SMTP_USER", "").strip()
    email_to = os.getenv("EMAIL_TO", "").strip() or smtp_user
    return EmailSettings(
        enabled=_parse_bool_env("EMAIL_ALERTS_ENABLED", default=False),
        smtp_host=os.getenv("SMTP_HOST", "smtp.gmail.com").strip() or "smtp.gmail.com",
        smtp_port=_parse_int_env("SMTP_PORT", 465),
        smtp_user=smtp_user,
        smtp_app_password=os.getenv("SMTP_APP_PASSWORD", "").strip(),
        email_to=email_to,
        max_per_day=max(1, _parse_int_env("EMAIL_MAX_PER_DAY", 20)),
        notify_close=_parse_bool_env("EMAIL_NOTIFY_CLOSE", default=False),
    )


@dataclass(frozen=True, slots=True)
class AppSettings:
    is_packaged: bool
    api_token: str
    replay_interval_sec: float
    binance_poll_sec: float
    default_feed: FeedMode
    default_timeframe: TimeframeType
    email: EmailSettings = field(default_factory=EmailSettings)
    max_ws_clients: int = 10
    allowed_origins: tuple[str, ...] = ("http://localhost:5173",)
    allowed_ws_origins: frozenset[str] = frozenset({"http://localhost:5173"})


def load_app_settings() -> AppSettings:
    is_packaged = os.getenv("GABTRADE_PACKAGED") == "1" or hasattr(sys, "_MEIPASS")
    api_token = os.getenv("GABTRADE_API_TOKEN")
    if not api_token:
        raise RuntimeError(
            "Brak wymaganego GABTRADE_API_TOKEN w zmiennych środowiskowych"
        )

    replay_interval_sec = max(0.5, float(os.getenv("GABTRADE_REPLAY_INTERVAL", "1.5")))
    binance_poll_sec = max(1.5, float(os.getenv("GABTRADE_BINANCE_POLL", "3.0")))
    default_feed: FeedMode = (
        "replay" if os.getenv("GABTRADE_FEED", "binance").lower() == "replay" else "binance"
    )
    raw_tf = os.getenv("GABTRADE_TIMEFRAME", "M15").upper()
    default_timeframe: TimeframeType = raw_tf if raw_tf in ("M5", "M15", "H1") else "M15"

    allowed_origins = ("null",) if is_packaged else ("http://localhost:5173",)
    allowed_ws_origins = (
        frozenset({"null", "file://"}) if is_packaged else frozenset(allowed_origins)
    )

    return AppSettings(
        is_packaged=is_packaged,
        api_token=api_token,
        replay_interval_sec=replay_interval_sec,
        binance_poll_sec=binance_poll_sec,
        default_feed=default_feed,
        default_timeframe=default_timeframe,
        email=load_email_settings(),
        allowed_origins=allowed_origins,
        allowed_ws_origins=allowed_ws_origins,
    )
