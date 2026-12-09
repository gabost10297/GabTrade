from bisect import bisect_right
from collections.abc import Sequence
from typing import Literal

from engine.candle_store import CandleStore
from engine.feed_base import TIMEFRAME_SECONDS
from engine.models import Candle, TimeframeType
from strategies.indicators import ema_series

HtfMode = Literal["off", "h1_ema50", "h1_ema20_50"]
HtfBias = Literal["UP", "DOWN", "NEUTRAL"]

HTF_MODES: tuple[HtfMode, ...] = ("off", "h1_ema50", "h1_ema20_50")


def compute_h1_bias_series(
    h1_candles: Sequence[Candle],
    mode: HtfMode,
    *,
    fast_period: int = 20,
    slow_period: int = 50,
    ema20: Sequence[float] | None = None,
    ema50: Sequence[float] | None = None,
) -> list[HtfBias]:
    """Wyznacza serię biasu H1 przyczynowo (bez lookahead) dla każdej świecy H1."""
    if mode not in HTF_MODES:
        raise ValueError(f"Nieznany tryb HTF: {mode}")
    if mode == "off" or not h1_candles:
        return []

    closes = [c.close for c in h1_candles]
    ema20_vals = list(ema20) if ema20 is not None else ema_series(closes, fast_period)
    ema50_vals = list(ema50) if ema50 is not None else ema_series(closes, slow_period)

    biases: list[HtfBias] = []
    for idx, candle in enumerate(h1_candles):
        if mode == "h1_ema50":
            left = candle.close
            right = ema50_vals[idx]
        else:  # h1_ema20_50
            left = ema20_vals[idx]
            right = ema50_vals[idx]

        if left > right:
            biases.append("UP")
        elif left < right:
            biases.append("DOWN")
        else:
            biases.append("NEUTRAL")
    return biases


def align_h1_biases_to_candles(
    base_candles: Sequence[Candle],
    base_timeframe: TimeframeType,
    h1_candles: Sequence[Candle],
    mode: HtfMode,
    *,
    fast_period: int = 20,
    slow_period: int = 50,
    ema20: Sequence[float] | None = None,
    ema50: Sequence[float] | None = None,
) -> list[HtfBias | None]:
    """Mapuje wyłącznie w pełni zamknięte świece H1 (h1_close_time <= t) do świec bazowych."""
    if mode not in HTF_MODES:
        raise ValueError(f"Nieznany tryb HTF: {mode}")
    if mode == "off":
        return [None] * len(base_candles)
    if not base_candles:
        return []
    if not h1_candles:
        return ["NEUTRAL"] * len(base_candles)

    is_sorted = all(
        h1_candles[i].time <= h1_candles[i + 1].time
        for i in range(len(h1_candles) - 1)
    )
    if is_sorted:
        ordered_h1 = h1_candles
        ordered_ema20 = ema20
        ordered_ema50 = ema50
    else:
        ordered_h1 = sorted(h1_candles, key=lambda c: c.time)
        ordered_ema20 = None
        ordered_ema50 = None

    h1_biases = compute_h1_bias_series(
        ordered_h1,
        mode,
        fast_period=fast_period,
        slow_period=slow_period,
        ema20=ordered_ema20,
        ema50=ordered_ema50,
    )

    base_tf_sec = TIMEFRAME_SECONDS[base_timeframe]
    h1_tf_sec = TIMEFRAME_SECONDS["H1"]
    h1_close_times = [c.time + h1_tf_sec for c in ordered_h1]

    aligned: list[HtfBias | None] = []
    for candle in base_candles:
        base_close_time = candle.time + base_tf_sec
        # Ostatnia w pełni zamknięta świeca H1: h1_close_time <= base_close_time
        idx = bisect_right(h1_close_times, base_close_time) - 1
        aligned.append("NEUTRAL" if idx < 0 else h1_biases[idx])
    return aligned


def build_htf_bias_table(
    base_candles: Sequence[Candle],
    base_timeframe: TimeframeType,
    h1_candles: Sequence[Candle],
    modes: Sequence[HtfMode] = HTF_MODES,
    *,
    fast_period: int = 20,
    slow_period: int = 50,
) -> dict[HtfMode, list[HtfBias | None]]:
    """Jednorazowo liczy EMA20 i EMA50 na H1 i buduje mapowania dla wszystkich trybów HTF."""
    ordered_h1 = (
        h1_candles
        if all(
            h1_candles[i].time <= h1_candles[i + 1].time
            for i in range(len(h1_candles) - 1)
        )
        else sorted(h1_candles, key=lambda c: c.time)
    )
    closes = [c.close for c in ordered_h1]
    ema20 = ema_series(closes, fast_period) if ordered_h1 else []
    ema50 = ema_series(closes, slow_period) if ordered_h1 else []

    return {
        mode: align_h1_biases_to_candles(
            base_candles=base_candles,
            base_timeframe=base_timeframe,
            h1_candles=ordered_h1,
            mode=mode,
            fast_period=fast_period,
            slow_period=slow_period,
            ema20=ema20,
            ema50=ema50,
        )
        for mode in modes
    }


def load_h1_candles_for_base(
    store: CandleStore,
    symbol: str,
    base_candles: Sequence[Candle],
    base_timeframe: TimeframeType,
    warmup_h1_bars: int = 200,
) -> list[Candle]:
    """Wczytuje świece H1 z lokalnego CandleStore wraz z buforem rozgrzewki dla EMA50."""
    if not base_candles:
        return []
    min_base_time = min(c.time for c in base_candles)
    max_base_close = max(c.time for c in base_candles) + TIMEFRAME_SECONDS[base_timeframe]
    h1_start = min_base_time - (max(0, warmup_h1_bars) * TIMEFRAME_SECONDS["H1"])
    return store.load_candles(
        symbol=symbol,
        timeframe="H1",
        start_time=h1_start,
        end_time=max_base_close,
    )
