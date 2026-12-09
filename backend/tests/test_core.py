import os
import sys
import tempfile
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from backtesting.htf import align_h1_biases_to_candles, build_htf_bias_table
from backtesting.runner import (
    compute_metrics,
    run_parameter_sweep,
    run_symbol_backtest,
    split_half_window_r,
)
from engine.candle_store import CandleStore
from engine.markets import is_in_session, load_market_profiles
from engine.models import Candle, MarketProfile, SignalLogEntry
from engine.replay_feed import ReplayFeed
from engine.settings import AppSettings, get_resource_path, load_app_settings
from engine.signal_tracker import SignalTracker, build_signal_entry, resolve_signal_on_candle
from engine.strategy_engine import StrategyEngine
from strategies import PullbackStrategy, create_strategy
from strategies.indicators import adx, atr, ema_series, rsi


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


def _make_candle(
    idx: int,
    open_p: float,
    high_p: float,
    low_p: float,
    close_p: float,
    spread: float = 0.1,
) -> Candle:
    return Candle(
        time=1_700_000_000 + idx * 300,
        open=round(open_p, 2),
        high=round(high_p, 2),
        low=round(low_p, 2),
        close=round(close_p, 2),
        volume=200.0,
        spread=spread,
        is_closed=True,
    )


def _ranging_candles(count: int = 250, center: float = 100.0) -> list[Candle]:
    candles: list[Candle] = []
    for i in range(count):
        if i % 2 == 0:
            open_p, close_p = center - 0.3, center + 0.3
        else:
            open_p, close_p = center + 0.3, center - 0.3
        candles.append(_make_candle(i, open_p, center + 0.6, center - 0.6, close_p))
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

    def test_adx_wilder_trend_vs_ranging_and_edge_cases(self) -> None:
        self.assertEqual(adx(_sample_candles(20), 14), 0.0)

        flat_candles = [_make_candle(i, 100.0, 100.0, 100.0, 100.0) for i in range(40)]
        self.assertEqual(adx(flat_candles, 14), 0.0)

        uptrend = [
            _make_candle(i, 100.0 + i * 1.0, 101.2 + i * 1.0, 99.8 + i * 1.0, 100.9 + i * 1.0)
            for i in range(40)
        ]
        self.assertGreater(adx(uptrend, 14), 50.0)

        sideways = _ranging_candles(60)
        self.assertLess(adx(sideways, 14), 20.0)

    def test_pullback_strategy_evaluates_and_builds_indicators(self) -> None:
        strategy = create_strategy("PullbackStrategy")
        profile = MarketProfile(symbol="BTC", max_spread=25.0, digits=2)
        candles = _sample_candles(80)

        history = strategy.build_indicator_history(candles, profile.digits)
        self.assertEqual(len(history["ema_fast"]), 80)
        self.assertEqual(len(history["ema_slow"]), 80)

        ev = strategy.evaluate(candles, profile, is_closed=True, in_session=True)
        self.assertEqual(ev.symbol, "BTC")
        self.assertEqual(ev.regime, "RANGING")
        self.assertEqual(ev.signal, "WAIT")
        self.assertIn("ema_fast_point", ev.overlays)
        self.assertIn("ema_slow_point", ev.overlays)

        out_of_session = strategy.evaluate(candles, profile, in_session=False)
        self.assertEqual(out_of_session.regime, "OUT_OF_SESSION")
        self.assertEqual(out_of_session.signal, "WAIT")

    def test_pullback_strategy_trend_quality_filters(self) -> None:
        strategy = create_strategy("PullbackStrategy")
        self.assertIsInstance(strategy, PullbackStrategy)
        assert isinstance(strategy, PullbackStrategy)
        self.assertTrue(strategy.use_ema200)
        self.assertEqual(strategy.min_adx, 0.0)
        self.assertEqual(strategy.min_sep_atr, 0.15)
        self.assertFalse(strategy.use_ema50_slope)

        profile = MarketProfile(symbol="US500", max_spread=2.0, digits=2)

        # 1. Konsolidacja (niska separacja EMA) -> RANGING
        ranging_ev = strategy.evaluate(_ranging_candles(250), profile)
        self.assertEqual(ranging_ev.regime, "RANGING")
        self.assertEqual(ranging_ev.signal, "WAIT")

        # 2. Silny trend wzrostowy: 249 świec rosnących + cofnięcie do EMA20 i odbicie
        uptrend = _sample_candles(249, start_price=100.0)
        closes_pre = [c.close for c in uptrend]
        ema20_val = ema_series(closes_pre, 20)[-1]
        # Świeca cofająca się do EMA20 i zamykająca powyżej EMA20 (z umiarkowanym RSI)
        pullback_bar = _make_candle(
            249,
            open_p=ema20_val + 0.1,
            high_p=ema20_val + 0.5,
            low_p=ema20_val - 0.1,
            close_p=ema20_val + 0.4,
        )
        uptrend_with_pullback = uptrend + [pullback_bar]
        buy_ev = strategy.evaluate(uptrend_with_pullback, profile)
        self.assertEqual(buy_ev.regime, "TREND_UP")
        self.assertEqual(buy_ev.signal, "BUY")

        # 3. Domyślny filtr EMA 200: gdy cena po długim spadku odbija krótkoterminowo,
        # ale wciąż jest poniżej EMA 200, sygnał BUY jest blokowany
        downtrend = [
            _make_candle(
                i,
                200.0 - i * 0.6,
                200.2 - i * 0.6,
                199.2 - i * 0.6,
                199.4 - i * 0.6,
            )
            for i in range(210)
        ]
        # Krótkie odbicie (35 świec wzrostowych), EMA20 > EMA50 i EMA50 rośnie, ale close < EMA200
        base = downtrend[-1].close
        rebound = [
            _make_candle(
                210 + i,
                base + i * 0.35,
                base + i * 0.35 + 0.3,
                base + i * 0.35 - 0.2,
                base + i * 0.35 + 0.25,
            )
            for i in range(39)
        ]
        rebound_closes = [c.close for c in (downtrend + rebound)]
        ema20_reb = ema_series(rebound_closes, 20)[-1]
        ema50_reb = ema_series(rebound_closes, 50)
        ema200_reb = ema_series(rebound_closes, 200)[-1]
        self.assertGreater(ema20_reb, ema50_reb[-1])
        self.assertGreater(ema50_reb[-1], ema50_reb[-6])
        self.assertLess(ema20_reb + 0.3, ema200_reb)

        blocked_buy_bar = _make_candle(
            249,
            open_p=ema20_reb + 0.05,
            high_p=ema20_reb + 0.35,
            low_p=ema20_reb - 0.1,
            close_p=ema20_reb + 0.25,
        )
        blocked_ev = strategy.evaluate(downtrend + rebound + [blocked_buy_bar], profile)
        self.assertEqual(blocked_ev.regime, "TREND_UP")
        self.assertEqual(blocked_ev.signal, "WAIT")

        # 4. Opcjonalny filtr nachylenia EMA 50 (domyślnie wyłączony, po włączeniu blokuje)
        up_base = [
            _make_candle(i, 100.0 + i * 0.5, 100.3 + i * 0.5, 99.8 + i * 0.5, 100.2 + i * 0.5)
            for i in range(244)
        ]
        drop_base = up_base[-1].close
        tail_drop = [
            _make_candle(
                244 + i,
                drop_base - i * 3.2,
                drop_base - i * 3.2 + 0.2,
                drop_base - i * 3.2 - 3.4,
                drop_base - (i + 1) * 3.2,
            )
            for i in range(6)
        ]
        slope_seq = up_base + tail_drop
        slope_closes = [c.close for c in slope_seq]
        slope_ema20 = ema_series(slope_closes, 20)[-1]
        slope_ema50 = ema_series(slope_closes, 50)
        self.assertGreater(slope_ema20, slope_ema50[-1])
        self.assertLess(slope_ema50[-1], slope_ema50[-6])

        default_unblocked = strategy.evaluate(slope_seq, profile)
        self.assertEqual(default_unblocked.regime, "TREND_UP")

        strict_strategy = create_strategy(
            "PullbackStrategy",
            use_ema200=True,
            min_adx=20.0,
            min_sep_atr=0.40,
            use_ema50_slope=True,
        )
        slope_blocked = strict_strategy.evaluate(slope_seq, profile)
        self.assertEqual(slope_blocked.regime, "RANGING")
        self.assertEqual(slope_blocked.signal, "WAIT")

        # 5. Silny trend spadkowy (close < EMA200) -> SELL po odbiciu do EMA20
        sell_trend = [
            _make_candle(
                i,
                300.0 - i * 0.6 + (0.4 if i % 4 == 3 else 0.0),
                300.3 - i * 0.6 + (0.4 if i % 4 == 3 else 0.0),
                299.1 - i * 0.6 + (0.4 if i % 4 == 3 else 0.0),
                299.4 - i * 0.6 + (0.4 if i % 4 == 3 else 0.0),
            )
            for i in range(249)
        ]
        sell_ema20 = ema_series([c.close for c in sell_trend], 20)[-1]
        sell_pullback = _make_candle(
            249,
            open_p=sell_ema20 - 0.1,
            high_p=sell_ema20 + 0.1,
            low_p=sell_ema20 - 0.5,
            close_p=sell_ema20 - 0.4,
        )
        sell_ev = strategy.evaluate(sell_trend + [sell_pullback], profile)
        self.assertEqual(sell_ev.regime, "TREND_DOWN")
        self.assertEqual(sell_ev.signal, "SELL")

    def test_warmup_defaults_are_250_candles(self) -> None:
        profile = MarketProfile(symbol="US500", max_spread=2.0, digits=2)
        res = run_symbol_backtest(profile, _sample_candles(249), "PullbackStrategy")
        self.assertEqual(res.closed_signals, [])
        self.assertEqual(sum(res.regime_counts.values()), 0)

        engine = StrategyEngine(config_path=get_resource_path("config/markets.yaml"))
        self.assertEqual(engine._warmup_bars, 250)

    def test_pullback_strategy_rr_sl_and_htf_bias_overrides(self) -> None:
        profile = MarketProfile(symbol="US500", atr_sl_multiplier=1.5, risk_reward=2.0, max_spread=2.0, digits=2)

        uptrend = _sample_candles(249, start_price=100.0)
        ema20_up = ema_series([c.close for c in uptrend], 20)[-1]
        buy_bar = _make_candle(
            249,
            open_p=ema20_up + 0.1,
            high_p=ema20_up + 0.5,
            low_p=ema20_up - 0.1,
            close_p=ema20_up + 0.4,
        )
        buy_seq = uptrend + [buy_bar]

        base_strat = PullbackStrategy()
        base_ev = base_strat.evaluate(buy_seq, profile)
        self.assertEqual(base_ev.signal, "BUY")
        self.assertEqual(base_ev.risk_reward, 2.0)
        assert base_ev.entry is not None and base_ev.stop_loss is not None and base_ev.take_profit is not None

        custom_strat = PullbackStrategy(rr_override=3.0, sl_atr_mult=2.5)
        custom_ev = custom_strat.evaluate(buy_seq, profile)
        self.assertEqual(custom_ev.signal, "BUY")
        self.assertEqual(custom_ev.risk_reward, 3.0)
        assert custom_ev.entry is not None and custom_ev.stop_loss is not None and custom_ev.take_profit is not None
        self.assertLess(custom_ev.stop_loss, base_ev.stop_loss)
        expected_sl = round(min(buy_bar.low, base_ev.ema_fast) - (2.5 * base_ev.atr), 2)
        self.assertEqual(custom_ev.stop_loss, expected_sl)
        expected_tp = round(custom_ev.entry + (custom_ev.entry - custom_ev.stop_loss) * 3.0, 2)
        self.assertEqual(custom_ev.take_profit, expected_tp)

        self.assertEqual(base_strat.evaluate(buy_seq, profile, htf_bias="UP").signal, "BUY")
        self.assertEqual(base_strat.evaluate(buy_seq, profile, htf_bias="DOWN").signal, "WAIT")
        self.assertEqual(base_strat.evaluate(buy_seq, profile, htf_bias="NEUTRAL").signal, "WAIT")

        sell_trend = [
            _make_candle(
                i,
                300.0 - i * 0.6 + (0.4 if i % 4 == 3 else 0.0),
                300.3 - i * 0.6 + (0.4 if i % 4 == 3 else 0.0),
                299.1 - i * 0.6 + (0.4 if i % 4 == 3 else 0.0),
                299.4 - i * 0.6 + (0.4 if i % 4 == 3 else 0.0),
            )
            for i in range(249)
        ]
        ema20_dn = ema_series([c.close for c in sell_trend], 20)[-1]
        sell_bar = _make_candle(
            249,
            open_p=ema20_dn - 0.1,
            high_p=ema20_dn + 0.1,
            low_p=ema20_dn - 0.5,
            close_p=ema20_dn - 0.4,
        )
        sell_seq = sell_trend + [sell_bar]
        self.assertEqual(base_strat.evaluate(sell_seq, profile, htf_bias="DOWN").signal, "SELL")
        self.assertEqual(base_strat.evaluate(sell_seq, profile, htf_bias="UP").signal, "WAIT")
        self.assertEqual(base_strat.evaluate(sell_seq, profile, htf_bias="NEUTRAL").signal, "WAIT")

        with self.assertRaises(ValueError):
            base_strat.evaluate(buy_seq, profile, htf_bias="INVALID")

    def test_h1_bias_mapping_has_zero_lookahead_bias(self) -> None:
        t0 = 1_700_002_800  # Wielokrotność 3600s
        h1_candles: list[Candle] = []
        for i in range(55):
            close_p = 100.0 + i * 1.0
            h1_candles.append(
                Candle(
                    time=t0 + i * 3600,
                    open=close_p - 0.5,
                    high=close_p + 0.5,
                    low=close_p - 0.8,
                    close=close_p,
                    volume=1000.0,
                    spread=0.1,
                )
            )
        # Świeca H1 #55 [t0 + 55h, t0 + 56h) gwałtownie spada poniżej EMA50 i ściąga EMA20 poniżej EMA50
        crash_start = 55
        for j in range(10):
            idx = crash_start + j
            close_p = 60.0 - j * 2.0
            h1_candles.append(
                Candle(
                    time=t0 + idx * 3600,
                    open=close_p + 1.0,
                    high=close_p + 1.5,
                    low=close_p - 0.5,
                    close=close_p,
                    volume=1000.0,
                    spread=0.1,
                )
            )

        t_crash_open = t0 + crash_start * 3600
        m5_bars = [
            Candle(time=t0 + 600, open=101.0, high=101.5, low=100.5, close=101.2, volume=50.0, spread=0.1),  # przed 1. zamknięciem H1
            Candle(time=t_crash_open + 3000, open=140.0, high=140.5, low=139.5, close=140.0, volume=50.0, spread=0.1),  # zamyka się 5 min przed końcem H1 #55
            Candle(time=t_crash_open + 3300, open=140.0, high=140.5, low=139.5, close=140.0, volume=50.0, spread=0.1),  # zamyka się dokładnie na końcu H1 #55
        ]
        biases_ema50 = align_h1_biases_to_candles(m5_bars, "M5", h1_candles, "h1_ema50")
        self.assertEqual(biases_ema50, ["NEUTRAL", "UP", "DOWN"])

        m15_bars = [
            Candle(time=t_crash_open + 1800, open=140.0, high=140.5, low=139.5, close=140.0, volume=50.0, spread=0.1),  # [30m, 45m)
            Candle(time=t_crash_open + 2700, open=140.0, high=140.5, low=139.5, close=140.0, volume=50.0, spread=0.1),  # [45m, 60m) -> dokładnie koniec H1 #55
        ]
        self.assertEqual(
            align_h1_biases_to_candles(m15_bars, "M15", h1_candles, "h1_ema50"),
            ["UP", "DOWN"],
        )

        # Test kontrfaktyczny: zmiana przyszłych (niezamkniętych) świec H1 nie może zmienić biasu wcześniejszego M5
        mutated_h1 = list(h1_candles)
        mutated_h1[55] = Candle(
            time=mutated_h1[55].time,
            open=150.0,
            high=999.0,
            low=140.0,
            close=999.0,
            volume=1000.0,
            spread=0.1,
        )
        early_m5 = [m5_bars[1]]
        self.assertEqual(
            align_h1_biases_to_candles(early_m5, "M5", h1_candles, "h1_ema20_50"),
            align_h1_biases_to_candles(early_m5, "M5", mutated_h1, "h1_ema20_50"),
        )
        self.assertEqual(align_h1_biases_to_candles(m5_bars, "M5", h1_candles, "off"), [None, None, None])

    def test_sweep_matches_run_symbol_backtest_and_splits_p1_p2(self) -> None:
        profile = MarketProfile(symbol="US500", atr_sl_multiplier=1.5, risk_reward=2.0, max_spread=2.0, digits=2)
        candles = _sample_candles(320, start_price=100.0)
        # Wstawiamy kilka cofnięć do EMA20 żeby wygenerować realne sygnały
        for idx in (255, 285, 305):
            ema20_val = ema_series([c.close for c in candles[:idx]], 20)[-1]
            candles[idx] = _make_candle(
                idx,
                open_p=ema20_val + 0.1,
                high_p=ema20_val + 0.5,
                low_p=ema20_val - 0.1,
                close_p=ema20_val + 0.4,
            )

        t0 = candles[0].time - (candles[0].time % 3600)
        h1_candles = [
            Candle(
                time=t0 + i * 3600,
                open=100.0 + i * 0.5,
                high=101.0 + i * 0.5,
                low=99.5 + i * 0.5,
                close=100.8 + i * 0.5,
                volume=500.0,
                spread=0.1,
            )
            for i in range(60)
        ]
        bias_table = build_htf_bias_table(candles, "M5", h1_candles)

        sweep = run_parameter_sweep(
            profile=profile,
            candles=candles,
            timeframe="M5",
            days=2,
            htf_bias_table=bias_table,
            rr_values=(2.0, 2.5),
            sl_atr_multipliers=(1.5, 2.25),
            htf_modes=("off", "h1_ema50"),
            break_even_r=1.0,
            fee_bps=4.0,
        )
        self.assertEqual(len(sweep.rows_sorted), 8)
        self.assertTrue(sweep.baseline_row.is_baseline)

        target_row = next(
            r for r in sweep.rows_sorted
            if r.rr == 2.5 and r.sl_atr_mult == 2.25 and r.htf_mode == "h1_ema50"
        )
        direct_res = run_symbol_backtest(
            profile=profile,
            candles=candles,
            strategy_name="PullbackStrategy",
            strategy=PullbackStrategy(rr_override=2.5, sl_atr_mult=2.25),
            break_even_r=1.0,
            fee_bps=4.0,
            htf_biases=bias_table["h1_ema50"],
        )
        direct_metrics = compute_metrics(direct_res.closed_signals)
        self.assertEqual(target_row.metrics["total"], direct_metrics["total"])
        self.assertAlmostEqual(float(target_row.metrics["total_r"]), float(direct_metrics["total_r"]), places=6)
        self.assertAlmostEqual(
            target_row.p1_r + target_row.p2_r,
            float(target_row.metrics["total_r"]),
            places=6,
        )
        p1, p2 = split_half_window_r(direct_res.closed_signals, candles[0].time, candles[-1].time)
        self.assertAlmostEqual(target_row.p1_r, p1, places=6)
        self.assertAlmostEqual(target_row.p2_r, p2, places=6)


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

    def test_break_even_activation_resolution_and_conservative_order(self) -> None:
        strategy = create_strategy("PullbackStrategy")
        profile = MarketProfile(symbol="US500", max_spread=1.0, digits=2)
        base_ev = strategy.evaluate(_sample_candles(60), profile)

        # 1. BUY: osiągnięcie +1R na bid_high przestawia SL na entry i oznacza BE
        buy_entry = SignalLogEntry(
            id="US500-1-BUY",
            time=1_700_000_000,
            symbol="US500",
            strategy="PullbackStrategy",
            signal="BUY",
            entry=120.0,
            stop_loss=118.0,
            take_profit=124.0,
            risk_reward=2.0,
            confidence=0.8,
            reason="test",
        )
        # spread=0.2 -> bid_high = 122.1 - 0.1 = 122.0 (+1R), bid_low = 119.5 - 0.1 = 119.4 (> 118.0)
        be_trigger_candle = Candle(
            time=1_700_000_300,
            open=120.0,
            high=122.1,
            low=119.5,
            close=121.5,
            volume=100.0,
            spread=0.2,
            is_closed=True,
        )
        self.assertFalse(resolve_signal_on_candle(buy_entry, be_trigger_candle, 2, break_even_r=1.0))
        self.assertEqual(buy_entry.outcome, "OPEN")
        self.assertTrue(buy_entry.is_breakeven)
        self.assertEqual(buy_entry.stop_loss, 120.0)

        tracker = SignalTracker(max_entries=10, break_even_r=1.0)
        tracker._entries.append(buy_entry)
        base_ev.entry = None
        overlays_ev = tracker.attach_active_position_overlays(base_ev)
        sl_line = next(line for line in overlays_ev.overlays["price_lines"] if line["id"] == "sl")
        self.assertEqual(sl_line["title"], "BE")
        self.assertEqual(sl_line["price"], 120.0)

        # Kolejna świeca dotyka entry (120.0) po bid_low -> zamknięcie jako BE (0.0R, 0.0 pkt)
        be_stop_candle = Candle(
            time=1_700_000_600,
            open=121.5,
            high=121.8,
            low=120.0,
            close=120.2,
            volume=100.0,
            spread=0.2,
            is_closed=True,
        )
        resolved = tracker.resolve_open_signals("US500", be_stop_candle, 2)
        self.assertEqual(len(resolved), 1)
        self.assertEqual(buy_entry.outcome, "BE")
        self.assertEqual(buy_entry.pnl_r, 0.0)
        self.assertEqual(buy_entry.pnl_points, 0.0)
        self.assertEqual(buy_entry.exit_price, 120.0)

        # 2. Konserwatywna kolejność na tej samej świecy: pierwotny SL przed aktywacją BE
        sell_entry = SignalLogEntry(
            id="US500-2-SELL",
            time=1_700_000_000,
            symbol="US500",
            strategy="PullbackStrategy",
            signal="SELL",
            entry=120.0,
            stop_loss=122.0,
            take_profit=116.0,
            risk_reward=2.0,
            confidence=0.8,
            reason="test",
        )
        both_candle = Candle(
            time=1_700_000_300,
            open=120.0,
            high=122.1,  # ask_high = 122.2 >= 122.0 (pierwotny SL)
            low=117.5,   # ask_low = 117.6 <= 118.0 (+1R)
            close=118.5,
            volume=100.0,
            spread=0.2,
            is_closed=True,
        )
        self.assertTrue(resolve_signal_on_candle(sell_entry, both_candle, 2, break_even_r=1.0))
        self.assertEqual(sell_entry.outcome, "LOSS")
        self.assertFalse(sell_entry.is_breakeven)
        self.assertEqual(sell_entry.pnl_r, -1.0)

        # 4. Domyślnie BE=OFF w resolve_signal_on_candle i SignalTracker
        default_no_be = SignalLogEntry(
            id="US500-4-BUY",
            time=1_700_000_000,
            symbol="US500",
            strategy="PullbackStrategy",
            signal="BUY",
            entry=120.0,
            stop_loss=118.0,
            take_profit=124.0,
            risk_reward=2.0,
            confidence=0.8,
            reason="test",
        )
        self.assertFalse(resolve_signal_on_candle(default_no_be, be_trigger_candle, 2))
        self.assertFalse(default_no_be.is_breakeven)
        self.assertEqual(default_no_be.stop_loss, 118.0)

        default_tracker = SignalTracker(max_entries=10)
        default_tracker._entries.append(default_no_be)
        default_tracker.resolve_open_signals("US500", be_trigger_candle, 2)
        self.assertFalse(default_no_be.is_breakeven)
        self.assertEqual(default_no_be.stop_loss, 118.0)

    def test_signal_entry_sl_pct_and_tp_pct(self) -> None:
        strategy = create_strategy("PullbackStrategy")
        profile = MarketProfile(symbol="GOLD", max_spread=2.0, digits=2)
        ev = strategy.evaluate(_sample_candles(60), profile)

        ev.signal = "BUY"
        ev.entry = 2000.0
        ev.stop_loss = 1970.0  # 1.50%
        ev.take_profit = 2090.0  # 4.50%
        ev.risk_reward = 3.0
        buy_entry = build_signal_entry(ev)
        self.assertIsNotNone(buy_entry)
        assert buy_entry is not None
        self.assertEqual(buy_entry.sl_pct, 1.5)
        self.assertEqual(buy_entry.tp_pct, 4.5)
        self.assertEqual(buy_entry.to_dict()["sl_pct"], 1.5)
        self.assertEqual(buy_entry.to_dict()["tp_pct"], 4.5)

        ev.signal = "SELL"
        ev.entry = 2500.0
        ev.stop_loss = 2530.75  # 1.23%
        ev.take_profit = 2407.75  # 3.69%
        sell_entry = build_signal_entry(ev)
        self.assertIsNotNone(sell_entry)
        assert sell_entry is not None
        self.assertEqual(sell_entry.sl_pct, 1.23)
        self.assertEqual(sell_entry.tp_pct, 3.69)

    def test_backtest_fee_bps_and_be_metrics(self) -> None:
        profile = MarketProfile(symbol="BTC", max_spread=25.0, digits=2)
        candles = _sample_candles(249, start_price=100.0)
        ema20_val = ema_series([c.close for c in candles], 20)[-1]
        pullback = _make_candle(
            249,
            open_p=ema20_val + 0.1,
            high_p=ema20_val + 0.5,
            low_p=ema20_val - 0.1,
            close_p=ema20_val + 0.4,
        )
        # Kolejna świeca osiąga +1R (aktywacja BE), a następna wraca do entry -> BE
        entry_est = pullback.close + (pullback.spread / 2.0)
        sl_est = min(pullback.low, round(ema20_val, 2)) - (profile.atr_sl_multiplier * round(atr(candles + [pullback], 14), 2))
        risk_est = entry_est - sl_est
        bar_be_trigger = _make_candle(
            250,
            open_p=entry_est,
            high_p=entry_est + risk_est + 0.2,
            low_p=entry_est - 0.1,
            close_p=entry_est + risk_est,
        )
        bar_be_exit = _make_candle(
            251,
            open_p=entry_est + risk_est,
            high_p=entry_est + risk_est + 0.1,
            low_p=entry_est - 0.2,
            close_p=entry_est,
        )
        seq = candles + [pullback, bar_be_trigger, bar_be_exit]

        res_default_be_off = run_symbol_backtest(
            profile, seq, "PullbackStrategy", fee_bps=0.0
        )
        self.assertEqual(res_default_be_off.closed_signals, [])
        self.assertIsNotNone(res_default_be_off.open_signal)

        res_no_fee = run_symbol_backtest(
            profile, seq, "PullbackStrategy", break_even_r=1.0, fee_bps=0.0
        )
        res_with_fee = run_symbol_backtest(
            profile, seq, "PullbackStrategy", break_even_r=1.0, fee_bps=4.0
        )
        self.assertEqual(len(res_no_fee.closed_signals), 1)
        sig_no_fee = res_no_fee.closed_signals[0]
        sig_with_fee = res_with_fee.closed_signals[0]
        self.assertEqual(sig_no_fee.outcome, "BE")
        self.assertEqual(sig_no_fee.pnl_r, 0.0)
        self.assertEqual(sig_with_fee.outcome, "BE")

        expected_fee_r = (sig_with_fee.entry * (2.0 * 4.0 / 10_000.0)) / abs(sig_with_fee.entry - sl_est)
        self.assertAlmostEqual(sig_with_fee.pnl_r or 0.0, -expected_fee_r, places=3)

        metrics = compute_metrics(res_with_fee.closed_signals)
        self.assertEqual(metrics["be"], 1)
        self.assertLess(float(metrics["total_r"]), 0.0)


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

    def test_load_market_profiles_includes_all_configured_markets(self) -> None:
        profiles = load_market_profiles(get_resource_path("config/markets.yaml"))
        self.assertEqual(list(profiles.keys()), ["GOLD", "US500", "US100"])

        for removed in ("BTC", "SILVER", "OIL"):
            self.assertNotIn(removed, profiles)

        gold = profiles["GOLD"]
        self.assertEqual(gold.binance_symbol, "XAUUSDT")
        self.assertTrue(gold.signals_enabled)
        self.assertEqual(gold.risk_reward, 3.0)
        self.assertEqual(gold.sl_atr_mult, 2.25)
        self.assertEqual(gold.atr_sl_multiplier, 2.25)
        self.assertEqual(gold.htf_filter, "h1_ema20_50")
        self.assertEqual(gold.digits, 2)

        us500 = profiles["US500"]
        self.assertEqual(us500.binance_symbol, "SPYUSDT")
        self.assertFalse(us500.signals_enabled)
        self.assertEqual(us500.session_start, "09:45")
        self.assertEqual(us500.session_end, "16:00")
        self.assertEqual(us500.risk_reward, 2.0)
        self.assertEqual(us500.sl_atr_mult, 1.5)
        self.assertEqual(us500.htf_filter, "off")
        self.assertEqual(us500.digits, 2)

        us100 = profiles["US100"]
        self.assertEqual(us100.binance_symbol, "QQQUSDT")
        self.assertFalse(us100.signals_enabled)
        self.assertEqual(us100.session_start, "09:45")
        self.assertEqual(us100.session_end, "16:00")
        self.assertEqual(us100.risk_reward, 2.0)
        self.assertEqual(us100.sl_atr_mult, 1.5)
        self.assertEqual(us100.htf_filter, "off")
        self.assertEqual(us100.digits, 2)

    def test_load_app_settings_requires_token(self) -> None:
        prev_token = os.environ.pop("GABTRADE_API_TOKEN", None)
        prev_tf = os.environ.pop("GABTRADE_TIMEFRAME", None)
        try:
            with self.assertRaises(RuntimeError):
                load_app_settings()
            os.environ["GABTRADE_API_TOKEN"] = "test-secret-token"
            settings = load_app_settings()
            self.assertEqual(settings.api_token, "test-secret-token")
            self.assertEqual(settings.default_timeframe, "M15")
        finally:
            if prev_token is not None:
                os.environ["GABTRADE_API_TOKEN"] = prev_token
            else:
                os.environ.pop("GABTRADE_API_TOKEN", None)
            if prev_tf is not None:
                os.environ["GABTRADE_TIMEFRAME"] = prev_tf
            else:
                os.environ.pop("GABTRADE_TIMEFRAME", None)


class StrategyEngineV030Tests(unittest.TestCase):
    def test_gold_profile_rr_sl_atr_and_h1_filter_in_strategy(self) -> None:
        profiles = load_market_profiles(get_resource_path("config/markets.yaml"))
        gold = profiles["GOLD"]
        strategy = PullbackStrategy()

        uptrend = _sample_candles(249, start_price=2600.0)
        ema20_up = ema_series([c.close for c in uptrend], 20)[-1]
        buy_bar = _make_candle(
            249,
            open_p=ema20_up + 0.1,
            high_p=ema20_up + 0.5,
            low_p=ema20_up - 0.1,
            close_p=ema20_up + 0.4,
        )
        seq = uptrend + [buy_bar]

        ev_up = strategy.evaluate(
            seq,
            gold,
            htf_bias="UP",
            sl_atr_mult=gold.sl_atr_mult,
        )
        self.assertEqual(ev_up.signal, "BUY")
        self.assertEqual(ev_up.risk_reward, 3.0)
        self.assertTrue(ev_up.signals_enabled)
        self.assertEqual(ev_up.htf_bias, "UP")
        assert ev_up.entry is not None and ev_up.stop_loss is not None and ev_up.take_profit is not None
        expected_sl = round(min(buy_bar.low, ev_up.ema_fast) - (2.25 * ev_up.atr), 2)
        self.assertEqual(ev_up.stop_loss, expected_sl)
        expected_tp = round(ev_up.entry + (ev_up.entry - ev_up.stop_loss) * 3.0, 2)
        self.assertEqual(ev_up.take_profit, expected_tp)

        # htf_bias=DOWN lub NEUTRAL blokuje BUY na GOLD
        self.assertEqual(
            strategy.evaluate(seq, gold, htf_bias="DOWN", sl_atr_mult=gold.sl_atr_mult).signal,
            "WAIT",
        )
        self.assertEqual(
            strategy.evaluate(seq, gold, htf_bias="NEUTRAL", sl_atr_mult=gold.sl_atr_mult).signal,
            "WAIT",
        )

    def test_engine_defaults_signals_enabled_guard_htf_and_ws_contract(self) -> None:
        import asyncio

        t0 = 1_796_720_400  # 2026-12-08 09:00 UTC (wtorek, w sesji GOLD i wkrótce US500)
        base_m15: list[Candle] = []
        price = 2600.0
        for i in range(250):
            open_p = price
            close_p = price + (0.6 if i % 4 != 3 else -0.4)
            base_m15.append(
                Candle(
                    time=t0 + i * 900,
                    open=round(open_p, 2),
                    high=round(max(open_p, close_p) + 0.3, 2),
                    low=round(min(open_p, close_p) - 0.3, 2),
                    close=round(close_p, 2),
                    volume=200.0,
                    spread=0.1,
                    is_closed=True,
                )
            )
            price = close_p

        ema20_val = ema_series([c.close for c in base_m15], 20)[-1]
        last_m15_time = base_m15[-1].time
        # Świeca cofnięcia w oknie sesji zarówno GOLD (UTC 07-20), jak i US500 (NY 09:45-16:00 -> UTC 14:45-21:00)
        # Wyrównujemy ostatnią świecę do 15:00 UTC (wtorek 2026-12-08 15:00 UTC = 10:00 NY)
        target_last_time = 1_796_742_000
        shift = (target_last_time - 900) - last_m15_time
        warmup_m15 = [
            Candle(
                time=c.time + shift,
                open=c.open,
                high=c.high,
                low=c.low,
                close=c.close,
                volume=c.volume,
                spread=c.spread,
                is_closed=True,
            )
            for c in base_m15
        ]
        pullback_m15 = Candle(
            time=target_last_time,
            open=round(ema20_val + 0.1, 2),
            high=round(ema20_val + 0.5, 2),
            low=round(ema20_val - 0.1, 2),
            close=round(ema20_val + 0.4, 2),
            volume=200.0,
            spread=0.1,
            is_closed=True,
        )

        # H1: 65 zamkniętych świec wzrostowych przed target_last_time + 1 NIEZAMKNIĘTA świeca spadkowa (test zero lookahead)
        h1_start = (target_last_time - (target_last_time % 3600)) - 65 * 3600
        h1_candles = [
            Candle(
                time=h1_start + i * 3600,
                open=round(2500.0 + i * 1.5, 2),
                high=round(2501.0 + i * 1.5, 2),
                low=round(2499.5 + i * 1.5, 2),
                close=round(2500.8 + i * 1.5, 2),
                volume=1000.0,
                spread=0.2,
                is_closed=True,
            )
            for i in range(65)
        ]
        # Bieżąca niezamknięta świeca H1 (15:00 UTC) mocno spada — musi zostać zignorowana!
        h1_candles.append(
            Candle(
                time=target_last_time - (target_last_time % 3600),
                open=2600.0,
                high=2600.0,
                low=100.0,
                close=100.0,
                volume=1000.0,
                spread=0.2,
                is_closed=False,
            )
        )

        class FakeFeed:
            mode = "binance"
            timeframe = "M15"
            poll_interval_sec = 3.0

            def __init__(self) -> None:
                self.h1_counts: list[int] = []

            async def fetch_initial_history(
                self, symbol: str, count: int = 150, timeframe: str | None = None
            ) -> list[Candle]:
                if timeframe == "H1":
                    self.h1_counts.append(count)
                    return list(h1_candles)
                return list(warmup_m15)

            async def fetch_latest(
                self, symbol: str, timeframe: str | None = None
            ) -> list[Candle]:
                if timeframe == "H1":
                    return [h1_candles[-2], h1_candles[-1]]
                return [pullback_m15]

        engine = StrategyEngine(config_path=get_resource_path("config/markets.yaml"))
        self.assertEqual(engine.timeframe, "M15")
        self.assertIsNone(engine._break_even_r)

        fake_feed = FakeFeed()
        engine._build_feed = lambda _mode, _tf: fake_feed  # type: ignore[method-assign]

        asyncio.run(engine.initialize())
        self.assertTrue(fake_feed.h1_counts and fake_feed.h1_counts[0] >= 60)

        updates, changed_signals = asyncio.run(engine.step_all())
        self.assertEqual(len(updates), 3)

        # GOLD (signals_enabled=True, htf_filter=h1_ema20_50) generuje BUY z rr=3.0 i sl_pct/tp_pct
        gold_signals = [s for s in changed_signals if s.symbol == "GOLD"]
        self.assertEqual(len(gold_signals), 1)
        self.assertEqual(gold_signals[0].signal, "BUY")
        self.assertEqual(gold_signals[0].risk_reward, 3.0)
        self.assertGreater(gold_signals[0].sl_pct, 0.0)
        self.assertGreater(gold_signals[0].tp_pct, 0.0)

        # US500 i US100 (signals_enabled=False): brak sygnałów w SignalTracker, ale reżim i wskaźniki działają
        self.assertEqual([s for s in changed_signals if s.symbol in ("US500", "US100")], [])
        log_symbols = {entry["symbol"] for entry in engine.get_signal_log()}
        self.assertEqual(log_symbols, {"GOLD"})

        overview = engine.get_overview()
        self.assertTrue(overview["GOLD"]["signals_enabled"])
        self.assertEqual(overview["GOLD"]["htf_bias"], "UP")
        self.assertFalse(overview["US500"]["signals_enabled"])
        self.assertIsNone(overview["US500"]["htf_bias"])
        self.assertEqual(overview["US500"]["regime"], "TREND_UP")
        self.assertEqual(overview["US500"]["signal"], "WAIT")
        self.assertIsNone(overview["US500"]["entry"])

        us500_snap = engine.get_snapshot("US500")
        self.assertFalse(us500_snap["signals_enabled"])
        self.assertIsNone(us500_snap["htf_bias"])
        self.assertGreater(len(us500_snap["candles"]), 0)
        self.assertGreater(len(us500_snap["indicators"]["ema_fast"]), 0)

        gold_snap = engine.get_snapshot("GOLD")
        self.assertTrue(gold_snap["signals_enabled"])
        self.assertEqual(gold_snap["htf_bias"], "UP")

        # Kontrakt ramek WS (jeśli fastapi jest dostępne w bieżącym środowisku)
        try:
            from api.ws import ConnectionManager

            ws_mgr = ConnectionManager(
                engine=engine,
                settings=AppSettings(
                    is_packaged=False,
                    api_token="test-token",
                    replay_interval_sec=1.5,
                    binance_poll_sec=3.0,
                    default_feed="binance",
                    default_timeframe="M15",
                ),
                app_version="0.3.0",
            )
            ws_overview = ws_mgr._overview_payload()
            self.assertEqual(ws_overview["markets"]["GOLD"]["htf_bias"], "UP")
            self.assertFalse(ws_overview["markets"]["US500"]["signals_enabled"])
            ws_snap = ws_mgr._snapshot_payload("GOLD")
            self.assertTrue(ws_snap["signals_enabled"])
            self.assertEqual(ws_snap["htf_bias"], "UP")
        except ModuleNotFoundError:
            pass

        # Backtest indeksów z signals_enabled=False nadal działa przy jawnym wywołaniu
        us500_profile = engine._profiles["US500"]
        bt_res = run_symbol_backtest(
            profile=us500_profile,
            candles=warmup_m15 + [pullback_m15],
            strategy_name="PullbackStrategy",
        )
        self.assertIsNotNone(bt_res.open_signal)
        assert bt_res.open_signal is not None
        self.assertEqual(bt_res.open_signal.signal, "BUY")

    def test_engine_replay_mode_initializes_and_steps_with_h1_bias(self) -> None:
        import asyncio

        engine = StrategyEngine(
            config_path=get_resource_path("config/markets.yaml"),
            feed_mode="replay",
        )
        asyncio.run(engine.initialize())
        self.assertEqual(engine.timeframe, "M15")
        self.assertEqual(engine.symbols, ["GOLD", "US500", "US100"])

        overview = engine.get_overview()
        self.assertIn(overview["GOLD"]["htf_bias"], ("UP", "DOWN", "NEUTRAL"))
        self.assertTrue(overview["GOLD"]["signals_enabled"])
        self.assertFalse(overview["US500"]["signals_enabled"])
        self.assertIsNone(overview["US500"]["htf_bias"])

        updates, changed = asyncio.run(engine.step_all())
        self.assertEqual(len(updates), 3)
        self.assertEqual([s for s in changed if s.symbol in ("US500", "US100")], [])


if __name__ == "__main__":
    unittest.main()
