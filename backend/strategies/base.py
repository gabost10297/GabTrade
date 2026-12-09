from collections.abc import Sequence
from typing import Protocol

from engine.models import Candle, MarketProfile, StrategyEvaluation


class Strategy(Protocol):
    name: str

    def build_indicator_history(
        self, candles: Sequence[Candle], digits: int
    ) -> dict[str, list[dict[str, float | int]]]: ...

    def evaluate(
        self,
        candles: Sequence[Candle],
        profile: MarketProfile,
        *,
        is_closed: bool = True,
        in_session: bool = True,
        has_open_position: bool = False,
        htf_bias: str | None = None,
        sl_atr_mult: float | None = None,
    ) -> StrategyEvaluation: ...