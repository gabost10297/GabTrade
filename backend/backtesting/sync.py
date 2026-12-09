import time
from datetime import datetime

from engine.binance_client import BinanceRestClient
from engine.candle_store import CandleStore
from engine.feed_base import TIMEFRAME_SECONDS
from engine.markets import resolve_timezone
from engine.models import MarketProfile, TimeframeType

_TYPICAL_SPREADS: dict[str, float] = {
    "GOLD": 0.30,
    "US500": 0.02,
    "US100": 0.03,
}


def _fmt_ts(unix_sec: int) -> str:
    tz = resolve_timezone("Europe/Warsaw")
    return datetime.fromtimestamp(unix_sec, tz=tz).strftime("%Y-%m-%d %H:%M")


def fetch_spread_for_backtest(
    profile: MarketProfile, client: BinanceRestClient | None = None
) -> float:
    """Pobiera bieżący spread z bookTicker; przy odczycie spoza limitu używa wartości typowej."""
    rest = client or BinanceRestClient(timeout_sec=6.0, user_agent="GabTrade-Backtest/0.2.0")
    typical = _TYPICAL_SPREADS.get(
        profile.symbol, round(profile.max_spread * 0.2, profile.digits)
    )

    try:
        live_spread = rest.fetch_book_spread(profile, timeout_sec=6.0)
        if 0.0 < live_spread <= profile.max_spread:
            return live_spread
        print(
            f"  [info] {profile.symbol}: bieżący spread ({live_spread}) poza limitem "
            f"({profile.max_spread}) — używam typowego spreadu {typical}."
        )
        return typical
    except Exception as exc:
        print(
            f"  [warn] {profile.symbol}: błąd bookTicker ({exc}) — "
            f"używam typowego spreadu {typical}."
        )
        return typical


def sync_symbol_history(
    store: CandleStore,
    profile: MarketProfile,
    timeframe: TimeframeType,
    target_days: int,
    spread: float,
    client: BinanceRestClient | None = None,
) -> int:
    """Dociąga brakujące świece (wstecz i do przodu) do lokalnego magazynu SQLite."""
    rest = client or BinanceRestClient(timeout_sec=10.0, user_agent="GabTrade-Backtest/0.2.0")
    interval_sec = TIMEFRAME_SECONDS[timeframe]
    now_sec = (int(time.time()) // interval_sec) * interval_sec
    target_start = now_sec - (target_days * 86_400)

    min_ts, max_ts, count = store.get_bounds(profile.symbol, timeframe)
    earliest_checked = store.get_earliest_checked(profile.symbol, timeframe)
    inserted_total = 0

    def log_progress(label: str):
        return lambda count_so_far: print(
            f"    {profile.symbol} ({label}): pobrano {count_so_far} świec...",
            flush=True,
        )

    if count == 0 or min_ts is None or max_ts is None:
        print(
            f"  {profile.symbol} ({profile.binance_symbol}): pełna synchronizacja "
            f"{target_days} dni ({timeframe})...",
            flush=True,
        )
        candles = rest.fetch_historical_range(
            profile,
            timeframe,
            target_start,
            now_sec,
            spread,
            on_batch=log_progress("start"),
        )
        inserted_total += store.upsert_candles(profile.symbol, timeframe, candles)
        store.mark_sync(profile.symbol, timeframe, earliest_checked=target_start)
        return inserted_total

    # 1. Uzupełnienie wstecz, jeśli żądane okno jest głębsze niż ostatnio sprawdzony zakres
    if earliest_checked is None or target_start < earliest_checked:
        if target_start <= min_ts - interval_sec:
            print(
                f"  {profile.symbol}: dociąganie starszej historii do {_fmt_ts(target_start)}...",
                flush=True,
            )
            older = rest.fetch_historical_range(
                profile,
                timeframe,
                target_start,
                min_ts - interval_sec,
                spread,
                on_batch=log_progress("backfill"),
            )
            inserted_total += store.upsert_candles(profile.symbol, timeframe, older)
        store.mark_sync(profile.symbol, timeframe, earliest_checked=target_start)

    # 2. Dociągnięcie najnowszych świec od ostatniego zapisanego timestampu
    if now_sec - max_ts >= interval_sec:
        newer = rest.fetch_historical_range(
            profile,
            timeframe,
            max_ts + interval_sec,
            now_sec,
            spread,
            on_batch=log_progress("update"),
        )
        inserted_total += store.upsert_candles(profile.symbol, timeframe, newer)
        store.mark_sync(
            profile.symbol,
            timeframe,
            earliest_checked=earliest_checked if earliest_checked is not None else min_ts,
        )

    return inserted_total
