import json
import time
import urllib.parse
import urllib.request
from typing import Any

from .feed_base import BINANCE_INTERVALS, TIMEFRAME_SECONDS
from .models import BinanceMarketType, Candle, MarketProfile, TimeframeType

BINANCE_BASE_URLS: dict[BinanceMarketType, str] = {
    "spot": "https://data-api.binance.vision/api/v3",
    "futures": "https://fapi.binance.com/fapi/v1",
}


class BinanceRestClient:
    """Wspólny synchroniczny klient publicznego API REST Binance (Spot + Futures)."""

    def __init__(
        self,
        timeout_sec: float = 8.0,
        user_agent: str = "GabTrade/0.2.0",
    ) -> None:
        self._timeout_sec = timeout_sec
        self._user_agent = user_agent

    def get_json(self, url: str, timeout_sec: float | None = None) -> Any:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": self._user_agent,
                "Accept": "application/json",
            },
        )
        timeout = timeout_sec if timeout_sec is not None else self._timeout_sec
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def fetch_book_spread(
        self, profile: MarketProfile, timeout_sec: float | None = None
    ) -> float:
        base_url = BINANCE_BASE_URLS[profile.binance_market]
        query = urllib.parse.urlencode({"symbol": profile.binance_symbol})
        data = self.get_json(f"{base_url}/ticker/bookTicker?{query}", timeout_sec=timeout_sec)
        bid = float(data["bidPrice"])
        ask = float(data["askPrice"])
        return max(0.0, round(ask - bid, profile.digits))

    @staticmethod
    def _parse_kline_row(
        row: list[Any], digits: int, spread: float, now_ms: int
    ) -> Candle:
        open_time_ms = int(row[0])
        close_time_ms = int(row[6])
        return Candle(
            time=open_time_ms // 1000,
            open=round(float(row[1]), digits),
            high=round(float(row[2]), digits),
            low=round(float(row[3]), digits),
            close=round(float(row[4]), digits),
            volume=round(float(row[5]), 2),
            spread=spread,
            is_closed=close_time_ms <= now_ms,
        )

    def fetch_latest_klines(
        self,
        profile: MarketProfile,
        timeframe: TimeframeType,
        limit: int,
        spread: float,
    ) -> list[Candle]:
        if not profile.binance_symbol:
            return []

        base_url = BINANCE_BASE_URLS[profile.binance_market]
        query = urllib.parse.urlencode(
            {
                "symbol": profile.binance_symbol,
                "interval": BINANCE_INTERVALS[timeframe],
                "limit": limit,
            }
        )
        raw_klines = self.get_json(f"{base_url}/klines?{query}")
        now_ms = int(time.time() * 1000)
        return [
            self._parse_kline_row(row, profile.digits, spread, now_ms)
            for row in raw_klines
        ]

    def fetch_historical_range(
        self,
        profile: MarketProfile,
        timeframe: TimeframeType,
        start_sec: int,
        end_sec: int,
        spread: float,
        on_batch: Any = None,
    ) -> list[Candle]:
        """Pobiera zamknięte świece z Binance w przedziale [start_sec, end_sec] z paginacją."""
        if start_sec >= end_sec or not profile.binance_symbol:
            return []

        base_url = BINANCE_BASE_URLS[profile.binance_market]
        interval = BINANCE_INTERVALS[timeframe]
        interval_ms = TIMEFRAME_SECONDS[timeframe] * 1000
        now_ms = int(time.time() * 1000)

        cursor_ms = start_sec * 1000
        end_ms = min(end_sec * 1000, now_ms)
        limit = 1000

        by_time: dict[int, Candle] = {}
        batch_num = 0

        while cursor_ms <= end_ms:
            query = urllib.parse.urlencode(
                {
                    "symbol": profile.binance_symbol,
                    "interval": interval,
                    "startTime": cursor_ms,
                    "endTime": end_ms,
                    "limit": limit,
                }
            )
            raw = self.get_json(f"{base_url}/klines?{query}", timeout_sec=10.0)
            if not raw:
                break

            batch_num += 1
            last_open_ms = cursor_ms
            for row in raw:
                open_time_ms = int(row[0])
                close_time_ms = int(row[6])
                last_open_ms = open_time_ms
                if close_time_ms > now_ms:
                    continue
                open_sec = open_time_ms // 1000
                if open_sec > end_sec:
                    continue
                by_time[open_sec] = self._parse_kline_row(
                    row, profile.digits, spread, now_ms
                )

            if on_batch is not None and batch_num % 10 == 0:
                on_batch(len(by_time))

            next_cursor = last_open_ms + interval_ms
            if next_cursor <= cursor_ms or len(raw) < limit:
                break
            cursor_ms = next_cursor
            time.sleep(0.12)

        return [by_time[ts] for ts in sorted(by_time)]
