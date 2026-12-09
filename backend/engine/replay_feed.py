import math
import random
import time
from dataclasses import dataclass

from .feed_base import TIMEFRAME_SECONDS
from .models import Candle, FeedMode, TimeframeType


@dataclass(slots=True)
class _FeedState:
    price: float
    step: float
    base_spread: float
    digits: int
    last_time: int
    tick_index: int = 0
    phase_offset: float = 0.0


_DEFAULT_SPECS: dict[str, tuple[float, float, float, int]] = {
    # symbol: (cena_startowa, zmienność_świecy_M5, bazowy_spread, digits)
    "GOLD": (2650.0, 3.2, 0.35, 2),
    "US500": (590.0, 0.85, 0.06, 2),
    "US100": (510.0, 1.1, 0.08, 2),
}


class ReplayFeed:
    """Deterministyczny generator świec OHLCV + spreadu zgodny z interfejsem MarketFeed."""

    mode: FeedMode = "replay"

    def __init__(
        self,
        symbols: list[str],
        timeframe: TimeframeType = "M15",
        seed: int = 42,
        poll_interval_sec: float = 1.5,
    ) -> None:
        self.timeframe: TimeframeType = timeframe
        self.poll_interval_sec = poll_interval_sec
        self._timeframe_sec = TIMEFRAME_SECONDS[timeframe]
        self._rng = random.Random(seed)
        self._states: dict[str, _FeedState] = {}
        self._h1_states: dict[str, _FeedState] = {}

        scale = math.sqrt(self._timeframe_sec / 300.0)
        h1_scale = math.sqrt(TIMEFRAME_SECONDS["H1"] / 300.0)
        now_sec = int(time.time())
        now_aligned = (now_sec // self._timeframe_sec) * self._timeframe_sec
        h1_aligned = ((now_sec // 3600) * 3600) - 3600

        for idx, symbol in enumerate(symbols):
            base_price, step, base_spread, digits = _DEFAULT_SPECS.get(
                symbol, (1000.0, 1.5, 0.2, 2)
            )
            self._states[symbol] = _FeedState(
                price=base_price,
                step=step * scale,
                base_spread=base_spread,
                digits=digits,
                last_time=now_aligned,
                phase_offset=idx * 1.7,
            )
            self._h1_states[symbol] = _FeedState(
                price=base_price,
                step=step * h1_scale,
                base_spread=base_spread,
                digits=digits,
                last_time=h1_aligned,
                phase_offset=idx * 1.7,
            )

    def _build_candle(self, state: _FeedState, bar_time: int) -> Candle:
        state.tick_index += 1
        t = state.tick_index

        macro_drift = math.sin((t / 28.0) + state.phase_offset) * (state.step * 0.45)
        pullback_wave = math.sin((t / 4.5) + state.phase_offset) * (state.step * 0.35)
        noise = self._rng.uniform(-state.step * 0.45, state.step * 0.45)

        open_price = state.price
        delta = macro_drift + pullback_wave + noise
        close_price = max(open_price + delta, state.step)

        wick_up = abs(self._rng.gauss(0.55, 0.25)) * state.step
        wick_down = abs(self._rng.gauss(0.55, 0.25)) * state.step
        high_price = max(open_price, close_price) + wick_up
        low_price = max(min(open_price, close_price) - wick_down, state.step * 0.5)

        spread = state.base_spread * self._rng.uniform(0.75, 1.35)
        volume = round(self._rng.uniform(120.0, 950.0), 2)

        state.price = close_price
        state.last_time = bar_time

        d = state.digits
        return Candle(
            time=bar_time,
            open=round(open_price, d),
            high=round(high_price, d),
            low=round(low_price, d),
            close=round(close_price, d),
            volume=volume,
            spread=round(spread, d),
            is_closed=True,
        )

    async def fetch_initial_history(
        self,
        symbol: str,
        count: int = 150,
        timeframe: TimeframeType | None = None,
    ) -> list[Candle]:
        target_tf = timeframe or self.timeframe
        if target_tf == "H1" and self.timeframe != "H1":
            state = self._h1_states[symbol]
            tf_sec = TIMEFRAME_SECONDS["H1"]
        else:
            state = self._states[symbol]
            tf_sec = self._timeframe_sec

        end_time = state.last_time
        start_time = end_time - (count - 1) * tf_sec

        return [
            self._build_candle(state, start_time + i * tf_sec)
            for i in range(count)
        ]

    async def fetch_latest(
        self,
        symbol: str,
        timeframe: TimeframeType | None = None,
    ) -> list[Candle]:
        target_tf = timeframe or self.timeframe
        if target_tf == "H1" and self.timeframe != "H1":
            state = self._h1_states[symbol]
            tf_sec = TIMEFRAME_SECONDS["H1"]
        else:
            state = self._states[symbol]
            tf_sec = self._timeframe_sec

        next_time = state.last_time + tf_sec
        return [self._build_candle(state, next_time)]