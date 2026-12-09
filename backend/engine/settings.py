import os
import sys
from dataclasses import dataclass
from pathlib import Path

from .models import FeedMode, TimeframeType


def get_backend_root() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))


def get_resource_path(relative_path: str) -> Path:
    return get_backend_root() / relative_path


@dataclass(frozen=True, slots=True)
class AppSettings:
    is_packaged: bool
    api_token: str
    replay_interval_sec: float
    binance_poll_sec: float
    default_feed: FeedMode
    default_timeframe: TimeframeType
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
        allowed_origins=allowed_origins,
        allowed_ws_origins=allowed_ws_origins,
    )
