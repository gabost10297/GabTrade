from typing import Protocol

from .models import Candle, FeedMode, TimeframeType

TIMEFRAME_SECONDS: dict[TimeframeType, int] = {
    "M5": 300,
    "M15": 900,
    "H1": 3600,
}

BINANCE_INTERVALS: dict[TimeframeType, str] = {
    "M5": "5m",
    "M15": "15m",
    "H1": "1h",
}


class MarketFeed(Protocol):
    mode: FeedMode
    timeframe: TimeframeType
    poll_interval_sec: float

    async def fetch_initial_history(self, symbol: str, count: int = 150) -> list[Candle]: ...

    async def fetch_latest(self, symbol: str) -> list[Candle]: ...