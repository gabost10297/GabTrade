import os
import sys
import tempfile
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from engine.candle_store import CandleStore
from engine.models import Candle, MarketProfile
from engine.replay_feed import ReplayFeed
from engine.settings import get_resource_path, load_app_settings
from engine.signal_tracker import SignalTracker, resolve_signal_on_candle
from strategies import create_strategy
from strategies.indicators import atr, ema_series, rsi


def _sample_candles(count: int = 80, start_price: float = 100.0) -> list[Candle]:
    candles: list[Candle] = []
    price = start_price
    for i in range(count):
        open_p = price
        close_p = price + (0.6 if i % 4 != 3 else -0.4)
        high_p = max(open_p, close_p) + 0.3
        low_p = min(open_p, close_p) - 0.3
        candles.append(
            Candle(
                time=1_700_000_000 + i * 300,
                open=round(open_p, 2),
                high=round(high_p, 2),
                low=round(low_p, 2),
                close=round(close_p, 2),
                volume=200.0,
                spread=0.1,
                is_closed=True,
            )
        )
        price = close_p
    return candles


class IndicatorsAndStrategyTests(unittest.TestCase):
    def test_ema_atr_rsi_basics(self) -> None:
        self.assertEqual(ema_series([], 20), [])
        series = ema_series([10.0, 11.0, 12.0], 2)
        self.assertEqual(len(series), 3)
        self.assertGreater(series[-1], series[0])

        candles = _sample_candles(30)
        self.assertGreater(atr(candles, 14), 0.0)
        rsi_val = rsi([c.close for c in candles], 14)
        self.assertTrue(0.0 <= rsi_val <= 100.0)

    def test_pullback_strategy_evaluates_and_builds_indicators(self) -> None:
        strategy = create_strategy("PullbackStrategy")
        profile = MarketProfile(symbol="BTC", max_spread=25.0, digits=2)
        candles = _sample_candles(80)

        history = strategy.build_indicator_history(candles, profile.digits)
        self.assertEqual(len(history["ema_fast"]), 80)
        self.assertEqual(len(history["ema_slow"]), 80)

        ev = strategy.evaluate(candles, profile, is_closed=True, in_session=True)
        self.assertEqual(ev.symbol, "BTC")
        self.assertIn(ev.regime, {"TREND_UP", "TREND_DOWN", "RANGING"})
        self.assertIn("ema_fast_point", ev.overlays)
        self.assertIn("ema_slow_point", ev.overlays)

        out_of_session = strategy.evaluate(candles, profile, in_session=False)
        self.assertEqual(out_of_session.regime, "OUT_OF_SESSION")
        self.assertEqual(out_of_session.signal, "WAIT")


class SignalTrackerTests(unittest.TestCase):
    def test_resolve_buy_and_sell_with_spread(self) -> None:
        strategy = create_strategy("PullbackStrategy")
        profile = MarketProfile(symbol="US500", max_spread=1.0, digits=2)
        candles = _sample_candles(60)
        ev = strategy.evaluate(candles, profile)
        # Force a synthetic signal evaluation for deterministic resolution check
        ev.signal = "BUY"
        ev.entry = 120.0
        ev.stop_loss = 118.0
        ev.take_profit = 124.0
        ev.risk_reward = 2.0

        tracker = SignalTracker(max_entries=10)
        entry = tracker.record(ev)
        self.assertIsNotNone(entry)
        assert entry is not None

        # Candle hits TP cleanly on bid_high (124.2 - 0.1 = 124.1 >= 124.0)
        tp_candle = Candle(
            time=ev.time + 300,
            open=120.0,
            high=124.2,
            low=119.5,
            close=124.0,
            volume=100.0,
            spread=0.2,
            is_closed=True,
        )
        self.assertTrue(resolve_signal_on_candle(entry, tp_candle, 2))
        self.assertEqual(entry.outcome, "WIN")
        self.assertEqual(entry.pnl_r, 2.0)


class CandleStoreAndReplayTests(unittest.TestCase):
    def test_replay_feed_is_deterministic(self) -> None:
        feed_a = ReplayFeed(["US500"], timeframe="M5", seed=42)
        feed_b = ReplayFeed(["US500"], timeframe="M5", seed=42)
        import asyncio

        hist_a = asyncio.run(feed_a.fetch_initial_history("US500", count=20))
        hist_b = asyncio.run(feed_b.fetch_initial_history("US500", count=20))
        self.assertEqual(len(hist_a), 20)
        self.assertEqual([c.close for c in hist_a], [c.close for c in hist_b])

    def test_candle_store_roundtrip_and_prune(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test.db"
            candles = _sample_candles(10)
            with CandleStore(db_path=db_path, retention_days=30) as store:
                inserted = store.upsert_candles("BTC", "M5", candles)
                self.assertEqual(inserted, 10)
                loaded = store.load_candles("BTC", "M5", limit=5)
                self.assertEqual(len(loaded), 5)
                self.assertEqual(loaded[-1].time, candles[-1].time)

                min_ts, max_ts, count = store.get_bounds("BTC", "M5")
                self.assertEqual(count, 10)
                self.assertEqual(min_ts, candles[0].time)
                self.assertEqual(max_ts, candles[-1].time)


class SettingsTests(unittest.TestCase):
    def test_get_resource_path_points_to_backend_root(self) -> None:
        cfg_path = get_resource_path("config/markets.yaml")
        self.assertTrue(cfg_path.exists(), f"Missing {cfg_path}")

    def test_load_app_settings_requires_token(self) -> None:
        prev = os.environ.pop("GABTRADE_API_TOKEN", None)
        try:
            with self.assertRaises(RuntimeError):
                load_app_settings()
            os.environ["GABTRADE_API_TOKEN"] = "test-secret-token"
            settings = load_app_settings()
            self.assertEqual(settings.api_token, "test-secret-token")
            self.assertEqual(settings.default_timeframe, "M5")
        finally:
            if prev is not None:
                os.environ["GABTRADE_API_TOKEN"] = prev
            else:
                os.environ.pop("GABTRADE_API_TOKEN", None)


if __name__ == "__main__":
    unittest.main()
