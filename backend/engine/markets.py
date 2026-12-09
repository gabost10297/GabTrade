from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from .models import MarketProfile

FALLBACK_PROFILES: dict[str, MarketProfile] = {
    "GOLD": MarketProfile(
        "GOLD",
        atr_sl_multiplier=2.25,
        sl_atr_mult=2.25,
        risk_reward=3.0,
        max_spread=1.2,
        digits=2,
        timezone="UTC",
        binance_symbol="XAUUSDT",
        binance_market="futures",
        session_start="07:00",
        session_end="20:00",
        session_weekdays=(0, 1, 2, 3, 4),
        signals_enabled=True,
        htf_filter="h1_ema20_50_200",
        profiles=(
            MarketProfile(
                "GOLD",
                atr_sl_multiplier=2.25,
                sl_atr_mult=2.25,
                risk_reward=2.0,
                max_spread=1.2,
                digits=2,
                timezone="UTC",
                binance_symbol="XAUUSDT",
                binance_market="futures",
                session_start="07:00",
                session_end="16:00",
                session_weekdays=(0, 1, 2, 3, 4),
                signals_enabled=True,
                htf_filter="h1_ema20_50_200",
                profile_id="A-INTRADAY",
                profile_label="A — INTRADAY",
                eod_close_utc="21:30",
            ),
            MarketProfile(
                "GOLD",
                atr_sl_multiplier=2.25,
                sl_atr_mult=2.25,
                risk_reward=3.0,
                max_spread=1.2,
                digits=2,
                timezone="UTC",
                binance_symbol="XAUUSDT",
                binance_market="futures",
                session_start="07:00",
                session_end="20:00",
                session_weekdays=(0, 1, 2, 3, 4),
                signals_enabled=True,
                htf_filter="h1_ema20_50_200",
                profile_id="B-SWING",
                profile_label="B — SWING",
                eod_close_utc=None,
            ),
        ),
    ),
    "US500": MarketProfile(
        "US500",
        atr_sl_multiplier=1.5,
        sl_atr_mult=1.5,
        risk_reward=2.0,
        max_spread=0.25,
        digits=2,
        timezone="America/New_York",
        binance_symbol="SPYUSDT",
        binance_market="futures",
        session_start="09:45",
        session_end="16:00",
        session_weekdays=(0, 1, 2, 3, 4),
        signals_enabled=False,
        htf_filter="off",
    ),
    "US100": MarketProfile(
        "US100",
        atr_sl_multiplier=1.5,
        sl_atr_mult=1.5,
        risk_reward=2.0,
        max_spread=0.25,
        digits=2,
        timezone="America/New_York",
        binance_symbol="QQQUSDT",
        binance_market="futures",
        session_start="09:45",
        session_end="16:00",
        session_weekdays=(0, 1, 2, 3, 4),
        signals_enabled=False,
        htf_filter="off",
    ),
}

_FALLBACK_TZ_OFFSETS: dict[str, tzinfo] = {
    "America/New_York": timezone(timedelta(hours=-5)),
    "Europe/London": timezone.utc,
    "Europe/Warsaw": timezone(timedelta(hours=1)),
    "UTC": timezone.utc,
}


def resolve_timezone(name: str) -> tzinfo:
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return _FALLBACK_TZ_OFFSETS.get(name, timezone.utc)


def _parse_hhmm(value: str) -> tuple[int, int]:
    hour_str, minute_str = value.strip().split(":")
    return int(hour_str), int(minute_str)


def is_in_session(profile: MarketProfile, unix_sec: int) -> bool:
    """Sprawdza, czy podany timestamp mieści się w zdefiniowanej sesji rynkowej."""
    if not profile.session_start or not profile.session_end:
        return True

    dt = datetime.fromtimestamp(unix_sec, tz=resolve_timezone(profile.timezone))
    if dt.weekday() not in profile.session_weekdays:
        return False

    start_h, start_m = _parse_hhmm(profile.session_start)
    end_h, end_m = _parse_hhmm(profile.session_end)
    now_minutes = dt.hour * 60 + dt.minute
    start_minutes = start_h * 60 + start_m
    end_minutes = end_h * 60 + end_m

    if start_minutes <= end_minutes:
        return start_minutes <= now_minutes < end_minutes
    return now_minutes >= start_minutes or now_minutes < end_minutes


def load_market_profiles(config_path: Path) -> dict[str, MarketProfile]:
    """Ładuje profile rynków z pliku YAML z bezpiecznym fallbackiem domyślnym."""
    if not config_path.exists():
        return dict(FALLBACK_PROFILES)

    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        return dict(FALLBACK_PROFILES)

    markets_raw = raw.get("markets", {})
    if not isinstance(markets_raw, dict) or not markets_raw:
        return dict(FALLBACK_PROFILES)

    profiles: dict[str, MarketProfile] = {}
    for symbol, cfg in markets_raw.items():
        if not isinstance(cfg, dict):
            continue
        fallback = FALLBACK_PROFILES.get(symbol, MarketProfile(symbol=symbol))
        risk_cfg = cfg.get("risk", {}) if isinstance(cfg.get("risk"), dict) else {}

        sl_atr_mult = cfg.get(
            "sl_atr_mult",
            cfg.get(
                "atr_sl_multiplier",
                risk_cfg.get(
                    "sl_atr_mult",
                    risk_cfg.get(
                        "atr_sl_multiplier",
                        cfg.get("atr_multiplier", fallback.sl_atr_mult),
                    ),
                ),
            ),
        )
        rr = cfg.get(
            "rr",
            cfg.get(
                "risk_reward",
                risk_cfg.get("rr", risk_cfg.get("risk_reward", fallback.risk_reward)),
            ),
        )
        max_spread = cfg.get(
            "max_spread", risk_cfg.get("max_spread", fallback.max_spread)
        )
        digits = cfg.get("digits", fallback.digits)
        tz = cfg.get("timezone", fallback.timezone)
        binance_symbol = cfg.get("binance_symbol", fallback.binance_symbol)
        binance_market = cfg.get("binance_market", fallback.binance_market)
        session_start = cfg.get("session_start", fallback.session_start)
        session_end = cfg.get("session_end", fallback.session_end)
        raw_days = cfg.get("session_weekdays", fallback.session_weekdays)
        weekdays = tuple(int(d) for d in raw_days) if raw_days else fallback.session_weekdays
        signals_enabled = bool(cfg.get("signals_enabled", fallback.signals_enabled))
        raw_htf = cfg.get("htf_filter", fallback.htf_filter)
        htf_filter = str(raw_htf).strip() if raw_htf else fallback.htf_filter

        raw_subprofiles = cfg.get("profiles")
        subprofiles: tuple[MarketProfile, ...] = ()
        if isinstance(raw_subprofiles, list) and raw_subprofiles:
            parsed_subs: list[MarketProfile] = []
            for sub_cfg in raw_subprofiles:
                if not isinstance(sub_cfg, dict):
                    continue
                sub_risk = sub_cfg.get("risk", {}) if isinstance(sub_cfg.get("risk"), dict) else {}
                sub_sl_mult = sub_cfg.get(
                    "sl_atr_mult",
                    sub_cfg.get(
                        "atr_sl_multiplier",
                        sub_risk.get("sl_atr_mult", sl_atr_mult),
                    ),
                )
                sub_rr = sub_cfg.get("rr", sub_cfg.get("risk_reward", sub_risk.get("rr", rr)))
                sub_start = sub_cfg.get("session_start", session_start)
                sub_end = sub_cfg.get("session_end", session_end)
                sub_days = sub_cfg.get("session_weekdays", weekdays)
                sub_weekdays = tuple(int(d) for d in sub_days) if sub_days else weekdays
                sub_signals_enabled = bool(sub_cfg.get("signals_enabled", signals_enabled))
                sub_raw_htf = sub_cfg.get("htf_filter", htf_filter)
                sub_htf = str(sub_raw_htf).strip() if sub_raw_htf else htf_filter
                raw_pid = sub_cfg.get("profile_id")
                pid = str(raw_pid).strip() if raw_pid else None
                raw_plabel = sub_cfg.get("label", sub_cfg.get("profile_label"))
                plabel = str(raw_plabel).strip() if raw_plabel else pid
                raw_eod = sub_cfg.get("eod_close_utc")
                eod_close = str(raw_eod).strip() if raw_eod else None
                parsed_subs.append(
                    MarketProfile(
                        symbol=symbol,
                        atr_sl_multiplier=float(sub_sl_mult),
                        sl_atr_mult=float(sub_sl_mult),
                        risk_reward=float(sub_rr),
                        max_spread=float(sub_cfg.get("max_spread", max_spread)),
                        digits=int(sub_cfg.get("digits", digits)),
                        timezone=str(sub_cfg.get("timezone", tz)),
                        binance_symbol=str(sub_cfg.get("binance_symbol", binance_symbol)),
                        binance_market="futures"
                        if sub_cfg.get("binance_market", binance_market) == "futures"
                        else "spot",
                        session_start=str(sub_start) if sub_start else None,
                        session_end=str(sub_end) if sub_end else None,
                        session_weekdays=sub_weekdays,
                        signals_enabled=sub_signals_enabled,
                        htf_filter=sub_htf,
                        profile_id=pid,
                        profile_label=plabel,
                        eod_close_utc=eod_close,
                    )
                )
            subprofiles = tuple(parsed_subs)
        elif fallback.profiles and not cfg:
            subprofiles = fallback.profiles

        profiles[symbol] = MarketProfile(
            symbol=symbol,
            atr_sl_multiplier=float(sl_atr_mult),
            sl_atr_mult=float(sl_atr_mult),
            risk_reward=float(rr),
            max_spread=float(max_spread),
            digits=int(digits),
            timezone=str(tz),
            binance_symbol=str(binance_symbol),
            binance_market="futures" if binance_market == "futures" else "spot",
            session_start=str(session_start) if session_start else None,
            session_end=str(session_end) if session_end else None,
            session_weekdays=weekdays,
            signals_enabled=signals_enabled,
            htf_filter=htf_filter,
            profiles=subprofiles,
        )

    return profiles or dict(FALLBACK_PROFILES)
