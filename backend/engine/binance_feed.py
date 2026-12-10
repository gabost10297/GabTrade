import asyncio
import logging

from .binance_client import BinanceRestClient
from .models import Candle, FeedMode, MarketProfile, TimeframeType

logger = logging.getLogger("gabtrade.binance_feed")


class BinanceFeed:
    """Publiczny asynchroniczny feed danych rynkowych Binance (Spot + Futures)."""

    mode: FeedMode = "binance"

    def __init__(
        self,
        profiles: dict[str, MarketProfile],
        timeframe: TimeframeType = "M15",
        poll_interval_sec: float = 3.0,
        timeout_sec: float = 6.0,
        client: BinanceRestClient | None = None,
    ) -> None:
        self._profiles = profiles
        self.timeframe: TimeframeType = timeframe
        self.poll_interval_sec = max(1.5, poll_interval_sec)
        self._client = client or BinanceRestClient(
            timeout_sec=timeout_sec,
            user_agent="GabTrade/0.2.0",
        )
        self._last_spread: dict[str, float] = {}

    def _fetch_spread_sync(self, profile: MarketProfile) -> float:
        try:
            spread = self._client.fetch_book_spread(profile)
            self._last_spread[profile.symbol] = spread
            return spread
        except Exception as exc:
            logger.warning("Nie udało się pobrać spreadu dla %s: %s", profile.symbol, exc)
            return self._last_spread.get(profile.symbol, 0.0)

    def _fetch_klines_sync(
        self,
        profile: MarketProfile,
        limit: int,
        timeframe: TimeframeType | None = None,
    ) -> list[Candle]:
        if not profile.binance_symbol:
            return []
        spread = self._fetch_spread_sync(profile)
        return self._client.fetch_latest_klines(
            profile=profile,
            timeframe=timeframe or self.timeframe,
            limit=limit,
            spread=spread,
        )

    async def fetch_initial_history(
        self,
        symbol: str,
        count: int = 150,
        timeframe: TimeframeType | None = None,
    ) -> list[Candle]:
        profile = self._profiles[symbol]
        safe_count = max(60, min(count, 500))
        return await asyncio.to_thread(
            self._fetch_klines_sync, profile, safe_count, timeframe
        )

    def _fetch_range_sync(
        self,
        profile: MarketProfile,
        start_sec: int,
        end_sec: int,
        timeframe: TimeframeType | None = None,
    ) -> list[Candle]:
        if not profile.binance_symbol or start_sec > end_sec:
            return []
        spread = self._fetch_spread_sync(profile)
        return self._client.fetch_historical_range(
            profile=profile,
            timeframe=timeframe or self.timeframe,
            start_sec=start_sec,
            end_sec=end_sec,
            spread=spread,
        )

    async def fetch_history_range(
        self,
        symbol: str,
        start_sec: int,
        end_sec: int,
        timeframe: TimeframeType | None = None,
    ) -> list[Candle]:
        profile = self._profiles[symbol]
        return await asyncio.to_thread(
            self._fetch_range_sync, profile, start_sec, end_sec, timeframe
        )

    async def fetch_latest(
        self,
        symbol: str,
        timeframe: TimeframeType | None = None,
    ) -> list[Candle]:
        profile = self._profiles[symbol]
        try:
            # limit=3 gwarantuje, że nie przegapimy finalnej wersji zamkniętej świecy
            return await asyncio.to_thread(
                self._fetch_klines_sync, profile, 3, timeframe
            )
        except Exception as exc:
            logger.warning("Błąd odświeżania świec dla %s: %s", symbol, exc)
            return []
