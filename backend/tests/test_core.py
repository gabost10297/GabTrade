import os
import sys
import tempfile
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from backtesting.htf import align_h1_biases_to_candles, build_htf_bias_table
from backtesting.report import print_report
from backtesting.runner import (
    compute_metrics,
    compute_trade_breakdown_stats,
    count_overnight_rollovers,
    run_parameter_sweep,
    run_symbol_backtest,
    split_half_window_r,
)
from engine.candle_store import CandleStore
from engine.email_notifier import (
    EmailCooldownError,
    EmailNotConfiguredError,
    EmailNotifier,
    EmailSendError,
)
from engine.markets import is_in_session, load_market_profiles
from engine.models import Candle, MarketProfile, SignalLogEntry
from engine.settings import AppSettings, EmailSettings, get_resource_path, load_app_settings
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


class CandleStoreTests(unittest.TestCase):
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
        self.assertEqual(gold.htf_filter, "h1_ema20_50_200")
        self.assertEqual(gold.digits, 2)
        self.assertEqual(len(gold.signal_profiles()), 2)
        prof_a, prof_b = gold.signal_profiles()
        self.assertEqual(prof_a.profile_id, "A-INTRADAY")
        self.assertEqual(prof_a.risk_reward, 2.0)
        self.assertEqual(prof_a.session_end, "16:00")
        self.assertEqual(prof_a.eod_close_utc, "21:30")
        self.assertEqual(prof_a.htf_filter, "h1_ema20_50_200")
        self.assertEqual(prof_b.profile_id, "B-SWING")
        self.assertEqual(prof_b.risk_reward, 3.0)
        self.assertEqual(prof_b.session_end, "20:00")
        self.assertIsNone(prof_b.eod_close_utc)
        self.assertEqual(prof_b.htf_filter, "h1_ema20_50_200")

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

        # H1: 250 zamkniętych świec wzrostowych przed target_last_time + 1 NIEZAMKNIĘTA świeca spadkowa (test zero lookahead)
        h1_start = (target_last_time - (target_last_time % 3600)) - 250 * 3600
        h1_candles = [
            Candle(
                time=h1_start + i * 3600,
                open=round(2300.0 + i * 1.2, 2),
                high=round(2301.0 + i * 1.2, 2),
                low=round(2299.5 + i * 1.2, 2),
                close=round(2300.8 + i * 1.2, 2),
                volume=1000.0,
                spread=0.2,
                is_closed=True,
            )
            for i in range(250)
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
        engine._build_feed = lambda _tf: fake_feed  # type: ignore[method-assign]

        asyncio.run(engine.initialize())
        self.assertTrue(fake_feed.h1_counts and fake_feed.h1_counts[0] >= 250)

        updates, changed_signals = asyncio.run(engine.step_all())
        self.assertEqual(len(updates), 3)

        # GOLD (Dual-Profile A-INTRADAY + B-SWING, htf_filter=h1_ema20_50_200) generuje oba sygnały BUY (RR=2.0 i RR=3.0)
        gold_signals = [s for s in changed_signals if s.symbol == "GOLD"]
        self.assertEqual(len(gold_signals), 2)
        by_pid = {s.profile_id: s for s in gold_signals}
        self.assertEqual(set(by_pid.keys()), {"A-INTRADAY", "B-SWING"})
        self.assertEqual(by_pid["A-INTRADAY"].signal, "BUY")
        self.assertEqual(by_pid["A-INTRADAY"].risk_reward, 2.0)
        self.assertEqual(by_pid["A-INTRADAY"].eod_close_utc, "21:30")
        self.assertEqual(by_pid["B-SWING"].signal, "BUY")
        self.assertEqual(by_pid["B-SWING"].risk_reward, 3.0)
        self.assertIsNone(by_pid["B-SWING"].eod_close_utc)
        for gs in gold_signals:
            self.assertGreater(gs.sl_pct, 0.0)
            self.assertGreater(gs.tp_pct, 0.0)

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
                    binance_poll_sec=3.0,
                    default_timeframe="M15",
                ),
                app_version="0.3.4",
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


class EmailNotifierTests(unittest.TestCase):
    @staticmethod
    def _sample_email_settings(
        *,
        enabled: bool = True,
        smtp_port: int = 465,
        max_per_day: int = 20,
        notify_close: bool = True,
        password: str = "abcd-efgh-ijkl-mnop",
    ) -> EmailSettings:
        return EmailSettings(
            enabled=enabled,
            smtp_host="smtp.gmail.com",
            smtp_port=smtp_port,
            smtp_user="sender@gmail.com",
            smtp_app_password=password,
            email_to="alerts+gabtrade@gmail.com",
            max_per_day=max_per_day,
            notify_close=notify_close,
        )

    def test_format_signal_email_subject_and_xstation_distances(self) -> None:
        notifier = EmailNotifier(self._sample_email_settings())
        gold = MarketProfile(
            symbol="GOLD",
            digits=2,
            risk_reward=3.0,
            sl_atr_mult=2.25,
            htf_filter="h1_ema20_50",
            signals_enabled=True,
        )
        sig = SignalLogEntry(
            id="GOLD-1796742000-BUY",
            time=1_796_742_000,  # 2026-12-08 15:00 UTC -> 16:00 CET (Europe/Warsaw)
            symbol="GOLD",
            strategy="PullbackStrategy",
            signal="BUY",
            entry=2650.0,
            stop_loss=2640.0,  # dist 10.00 -> 0.38%
            take_profit=2680.0,  # dist 30.00 -> 1.13%
            risk_reward=3.0,
            confidence=0.82,
            reason="Odbicie wzrostowe po cofnięciu do EMA20",
            sl_pct=0.38,
            tp_pct=1.13,
        )

        msg = notifier.format_signal_email(sig, gold, htf_bias="UP", timeframe="M15")
        self.assertEqual(
            msg["Subject"],
            "[GABTRADE] GOLD BUY (M15 | H1:UP) | SL -0.38% | TP +1.13%",
        )
        self.assertEqual(msg["From"], "sender@gmail.com")
        self.assertEqual(msg["To"], "alerts+gabtrade@gmail.com")

        plain = msg.get_body(preferencelist=("plain",)).get_content()
        html_part = msg.get_body(preferencelist=("html",)).get_content()
        for text in (plain, html_part):
            self.assertIn("-0.38% (10.00)", text)
            self.assertIn("+1.13% (30.00)", text)
            self.assertIn("2650.00", text)
            self.assertIn("2640.00", text)
            self.assertIn("2680.00", text)
            self.assertIn("16:00", text)
            self.assertIn("H1:UP" if "H1:UP" in text else "UP", text)

    def test_notify_signal_deduplication_daily_limit_and_smtp_ports(self) -> None:
        import asyncio
        from datetime import date, timedelta
        from unittest.mock import MagicMock, patch

        current_day = [date(2026, 12, 9)]
        settings = self._sample_email_settings(smtp_port=465, max_per_day=2)
        notifier = EmailNotifier(settings, utc_date_provider=lambda: current_day[0])
        gold = MarketProfile(symbol="GOLD", digits=2, risk_reward=3.0, signals_enabled=True)

        def make_sig(ts: int) -> SignalLogEntry:
            return SignalLogEntry(
                id=f"GOLD-{ts}-BUY",
                time=ts,
                symbol="GOLD",
                strategy="PullbackStrategy",
                signal="BUY",
                entry=2650.0,
                stop_loss=2640.0,
                take_profit=2680.0,
                risk_reward=3.0,
                confidence=0.8,
                reason="test",
                sl_pct=0.38,
                tp_pct=1.13,
            )

        with patch("engine.email_notifier.smtplib.SMTP_SSL") as mock_ssl:
            smtp_inst = MagicMock()
            mock_ssl.return_value.__enter__.return_value = smtp_inst

            # 1. Wysyłka ok i deduplikacja identycznego sygnału
            self.assertTrue(
                asyncio.run(notifier.notify_signal(make_sig(100), gold, "UP", "M15"))
            )
            self.assertFalse(
                asyncio.run(notifier.notify_signal(make_sig(100), gold, "UP", "M15"))
            )
            self.assertEqual(smtp_inst.send_message.call_count, 1)
            self.assertEqual(notifier.get_status()["sent_today"], 1)

            # 2. Drugi sygnał mieści się w limicie 2/dzień, trzeci zostaje zablokowany
            self.assertTrue(
                asyncio.run(notifier.notify_signal(make_sig(200), gold, "UP", "M15"))
            )
            self.assertFalse(
                asyncio.run(notifier.notify_signal(make_sig(300), gold, "UP", "M15"))
            )
            self.assertEqual(smtp_inst.send_message.call_count, 2)
            self.assertEqual(notifier.get_status()["sent_today"], 2)

            # 3. Reset limitu po zmianie daty UTC
            current_day[0] = current_day[0] + timedelta(days=1)
            self.assertEqual(notifier.get_status()["sent_today"], 0)
            self.assertTrue(
                asyncio.run(notifier.notify_signal(make_sig(400), gold, "UP", "M15"))
            )
            self.assertEqual(smtp_inst.send_message.call_count, 3)

        # Port 587 -> STARTTLS
        notifier_587 = EmailNotifier(self._sample_email_settings(smtp_port=587))
        with patch("engine.email_notifier.smtplib.SMTP") as mock_smtp:
            smtp_587 = MagicMock()
            mock_smtp.return_value.__enter__.return_value = smtp_587
            self.assertTrue(
                asyncio.run(notifier_587.notify_signal(make_sig(500), gold, "UP", "M15"))
            )
            smtp_587.starttls.assert_called_once()
            smtp_587.login.assert_called_once_with("sender@gmail.com", "abcd-efgh-ijkl-mnop")

    def test_send_test_email_cooldown_and_no_secret_leak(self) -> None:
        import asyncio
        import json
        from unittest.mock import MagicMock, patch

        secret = "super-secret-16ch"
        settings = self._sample_email_settings(password=secret)
        now_mono = [100.0]
        notifier = EmailNotifier(settings, monotonic_provider=lambda: now_mono[0])

        # Brak sekretu w repr i statusie
        self.assertNotIn(secret, repr(settings))
        status_json = json.dumps(notifier.get_status())
        self.assertNotIn(secret, status_json)

        with patch("engine.email_notifier.smtplib.SMTP_SSL") as mock_ssl:
            smtp_inst = MagicMock()
            mock_ssl.return_value.__enter__.return_value = smtp_inst

            asyncio.run(notifier.send_test_email())
            sent_msg = smtp_inst.send_message.call_args[0][0]
            self.assertEqual(
                sent_msg["Subject"],
                "[GABTRADE] TEST — konfiguracja alertow OK",
            )

            # Ponowna próba przed upływem 15s -> EmailCooldownError
            now_mono[0] = 105.0
            with self.assertRaises(EmailCooldownError):
                asyncio.run(notifier.send_test_email())

            # Po 15s ponownie dozwolone, a wyjątek SMTP nie może ujawnić hasła w logach ani błędzie
            now_mono[0] = 116.0
            smtp_inst.login.side_effect = RuntimeError(f"Auth failed with {secret}")
            with self.assertLogs("gabtrade.email", level="WARNING") as cm:
                with self.assertRaises(EmailSendError) as err_ctx:
                    asyncio.run(notifier.send_test_email())

            self.assertNotIn(secret, str(err_ctx.exception))
            self.assertNotIn(secret, "\n".join(cm.output))

        disabled_notifier = EmailNotifier(self._sample_email_settings(enabled=False))
        with self.assertRaises(EmailNotConfiguredError):
            asyncio.run(disabled_notifier.send_test_email())

    def test_strategy_engine_blocks_email_in_warmup_and_preview_markets(self) -> None:
        import asyncio
        from unittest.mock import MagicMock, patch

        t0 = 1_796_720_400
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
        target_last_time = 1_796_742_000
        shift = (target_last_time - 900) - base_m15[-1].time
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
        h1_start = (target_last_time - (target_last_time % 3600)) - 250 * 3600
        h1_candles = [
            Candle(
                time=h1_start + i * 3600,
                open=round(2300.0 + i * 1.2, 2),
                high=round(2301.0 + i * 1.2, 2),
                low=round(2299.5 + i * 1.2, 2),
                close=round(2300.8 + i * 1.2, 2),
                volume=1000.0,
                spread=0.2,
                is_closed=True,
            )
            for i in range(250)
        ]

        class LiveFakeFeed:
            mode = "binance"
            timeframe = "M15"
            poll_interval_sec = 3.0

            def __init__(self, include_pullback_in_warmup: bool) -> None:
                self._include_pullback = include_pullback_in_warmup

            async def fetch_initial_history(
                self, symbol: str, count: int = 150, timeframe: str | None = None
            ) -> list[Candle]:
                if timeframe == "H1":
                    return list(h1_candles)
                return list(warmup_m15 + ([pullback_m15] if self._include_pullback else []))

            async def fetch_latest(
                self, symbol: str, timeframe: str | None = None
            ) -> list[Candle]:
                if timeframe == "H1":
                    return [h1_candles[-1]]
                return [pullback_m15]

        settings = self._sample_email_settings()
        with patch("engine.email_notifier.smtplib.SMTP_SSL") as mock_ssl:
            smtp_inst = MagicMock()
            mock_ssl.return_value.__enter__.return_value = smtp_inst

            # 1. Warmup w trybie live -> brak e-maila dla historycznego pullbacku z warmupu
            warmup_notifier = EmailNotifier(settings)
            warmup_engine = StrategyEngine(
                config_path=get_resource_path("config/markets.yaml"),
                email_notifier=warmup_notifier,
            )
            warmup_engine._build_feed = lambda _tf: LiveFakeFeed(True)  # type: ignore[method-assign]
            asyncio.run(warmup_engine.initialize())
            self.assertEqual(smtp_inst.send_message.call_count, 0)

            # 2. Nowy sygnał live po warmupie -> e-mail wyłącznie dla GOLD (signals_enabled=True),
            # nigdy dla US500/US100 (signals_enabled=False)
            live_notifier = EmailNotifier(settings)
            live_engine = StrategyEngine(
                config_path=get_resource_path("config/markets.yaml"),
                email_notifier=live_notifier,
            )
            live_engine._build_feed = lambda _tf: LiveFakeFeed(False)  # type: ignore[method-assign]
            asyncio.run(live_engine.initialize())
            self.assertEqual(smtp_inst.send_message.call_count, 0)

            asyncio.run(live_engine.step_all())
            self.assertEqual(smtp_inst.send_message.call_count, 1)
            sent_msg = smtp_inst.send_message.call_args[0][0]
            self.assertEqual(
                sent_msg["Subject"],
                "[GABTRADE][A+B] GOLD BUY (M15 | H1:UP)",
            )


class BacktestDurationAndIntradayTests(unittest.TestCase):
    def test_count_overnight_rollovers_22_utc(self) -> None:
        from datetime import datetime, timezone

        def ts(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
            return int(datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp())

        # Intraday bez przekroczenia 22:00 UTC
        self.assertEqual(
            count_overnight_rollovers(ts(2026, 12, 2, 8, 0), ts(2026, 12, 2, 19, 45)),
            0,
        )
        # Jedno przekroczenie 22:00 UTC
        self.assertEqual(
            count_overnight_rollovers(ts(2026, 12, 2, 17, 45), ts(2026, 12, 3, 14, 15)),
            1,
        )
        # Przypadki brzegowe wokół 22:00 UTC
        self.assertEqual(
            count_overnight_rollovers(ts(2026, 12, 2, 21, 45), ts(2026, 12, 2, 22, 0)),
            1,
        )
        self.assertEqual(
            count_overnight_rollovers(ts(2026, 12, 2, 22, 0), ts(2026, 12, 2, 22, 15)),
            0,
        )
        self.assertEqual(
            count_overnight_rollovers(ts(2026, 12, 2, 22, 15), ts(2026, 12, 3, 21, 45)),
            0,
        )
        # Wielodniowe przetrzymanie (3 noce)
        self.assertEqual(
            count_overnight_rollovers(ts(2026, 12, 2, 10, 0), ts(2026, 12, 5, 10, 0)),
            3,
        )

    def test_compute_trade_breakdown_stats_duration_intraday_and_direction(self) -> None:
        from datetime import datetime, timezone

        t0 = int(datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc).timestamp())

        def mk_trade(
            tid: str,
            side: str,
            outcome: str,
            pnl_r: float,
            open_h: float,
            close_h: float,
        ) -> SignalLogEntry:
            open_ts = t0 + int(open_h * 3600)
            close_ts = t0 + int(close_h * 3600)
            nights = count_overnight_rollovers(open_ts, close_ts)
            return SignalLogEntry(
                id=tid,
                time=open_ts,
                symbol="GOLD",
                strategy="PullbackStrategy",
                signal=side,  # type: ignore[arg-type]
                entry=2600.0,
                stop_loss=2590.0 if side == "BUY" else 2610.0,
                take_profit=2630.0 if side == "BUY" else 2570.0,
                risk_reward=3.0,
                confidence=0.8,
                reason="test",
                outcome=outcome,  # type: ignore[arg-type]
                exit_price=2630.0,
                resolved_time=close_ts,
                closed_at=close_ts,
                duration_hours=(close_ts - open_ts) / 3600.0,
                overnight_nights=nights,
                pnl_points=10.0 * pnl_r,
                pnl_r=pnl_r,
            )

        trades = [
            # Intraday WIN BUY (08:00 -> 10:00, 2.0h, 0 nocy)
            mk_trade("1", "BUY", "WIN", 3.0, 0.0, 2.0),
            # Intraday LOSS BUY (11:00 -> 12:00, 1.0h, 0 nocy)
            mk_trade("2", "BUY", "LOSS", -1.0, 3.0, 4.0),
            # Overnight WIN SELL (17:00 -> +1d 13:00, 20.0h, 1 noc)
            mk_trade("3", "SELL", "WIN", 3.0, 9.0, 29.0),
            # Overnight WIN SELL (18:00 -> +2d 18:00, 48.0h, 2 noce)
            mk_trade("4", "SELL", "WIN", 3.0, 10.0, 58.0),
            # Overnight LOSS BUY (18:00 -> +1d 12:00, 18.0h, 1 noc)
            mk_trade("5", "BUY", "LOSS", -1.0, 10.0, 28.0),
        ]

        stats = compute_trade_breakdown_stats(trades)
        self.assertEqual(stats.total, 5)

        # WIN durations: [2.0, 20.0, 48.0]
        self.assertEqual(stats.win_duration.count, 3)
        self.assertAlmostEqual(stats.win_duration.median_hours or 0.0, 20.0, places=4)
        self.assertAlmostEqual(stats.win_duration.mean_hours or 0.0, 70.0 / 3.0, places=4)
        self.assertAlmostEqual(stats.win_duration.max_hours or 0.0, 48.0, places=4)

        # LOSS durations: [1.0, 18.0]
        self.assertEqual(stats.loss_duration.count, 2)
        self.assertAlmostEqual(stats.loss_duration.median_hours or 0.0, 9.5, places=4)
        self.assertAlmostEqual(stats.loss_duration.mean_hours or 0.0, 9.5, places=4)
        self.assertAlmostEqual(stats.loss_duration.max_hours or 0.0, 18.0, places=4)

        # Intraday (0 nocy): 2 trades (1 WIN, 1 LOSS) -> WR 50.0%, +2.00R
        self.assertEqual(stats.intraday.count, 2)
        self.assertAlmostEqual(stats.intraday.win_rate, 50.0, places=2)
        self.assertAlmostEqual(stats.intraday.total_r, 2.0, places=4)

        # Overnight (>=1 noc): 3 trades (2 WIN, 1 LOSS) -> WR 66.7%, +5.00R
        self.assertEqual(stats.overnight.count, 3)
        self.assertAlmostEqual(stats.overnight.win_rate, 200.0 / 3.0, places=2)
        self.assertAlmostEqual(stats.overnight.total_r, 5.0, places=4)

        # BUY: 3 trades (1 WIN, 2 LOSS) -> WR 33.3%, +1.00R, 1 noc
        self.assertEqual(stats.buy.count, 3)
        self.assertAlmostEqual(stats.buy.win_rate, 100.0 / 3.0, places=2)
        self.assertAlmostEqual(stats.buy.total_r, 1.0, places=4)
        self.assertEqual(stats.buy.nights, 1)

        # SELL: 2 trades (2 WIN) -> WR 100.0%, +6.00R, 3 noce
        self.assertEqual(stats.sell.count, 2)
        self.assertAlmostEqual(stats.sell.win_rate, 100.0, places=2)
        self.assertAlmostEqual(stats.sell.total_r, 6.0, places=4)
        self.assertEqual(stats.sell.nights, 3)

    def test_max_hold_hours_closes_at_candle_close_with_spread_and_fee_without_breaking_sl_tp(
        self,
    ) -> None:
        import contextlib
        import io
        from datetime import datetime, timezone

        profile = MarketProfile(symbol="BTC", max_spread=25.0, digits=2, risk_reward=3.0)
        t0 = int(datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc).timestamp())

        def bar(idx: int, open_p: float, high_p: float, low_p: float, close_p: float, spread: float = 0.2) -> Candle:
            return Candle(
                time=t0 + idx * 900,
                open=round(open_p, 2),
                high=round(high_p, 2),
                low=round(low_p, 2),
                close=round(close_p, 2),
                volume=200.0,
                spread=spread,
                is_closed=True,
            )

        candles: list[Candle] = []
        price = 100.0
        for i in range(249):
            open_p = price
            close_p = price + (0.6 if i % 4 != 3 else -0.4)
            candles.append(bar(i, open_p, max(open_p, close_p) + 0.3, min(open_p, close_p) - 0.3, close_p, spread=0.1))
            price = close_p

        ema20_val = ema_series([c.close for c in candles], 20)[-1]
        pullback = bar(249, ema20_val + 0.1, ema20_val + 0.5, ema20_val - 0.1, ema20_val + 0.4, spread=0.2)
        entry_est = round(pullback.close + 0.1, 2)

        # Kolejne świece M15 nie dotykają SL ani TP (oscylują lekko powyżej entry)
        # idx=253 jest 4 * 900s = 1.0h po pullback (idx=249)
        hold_bars = [
            bar(250, entry_est, entry_est + 0.5, entry_est - 0.2, entry_est + 0.3, spread=0.2),
            bar(251, entry_est + 0.3, entry_est + 0.6, entry_est - 0.1, entry_est + 0.4, spread=0.2),
            bar(252, entry_est + 0.4, entry_est + 0.7, entry_est, entry_est + 0.5, spread=0.2),
            bar(253, entry_est + 0.5, entry_est + 1.1, entry_est + 0.2, entry_est + 1.0, spread=0.2),
        ]
        seq = candles + [pullback] + hold_bars

        # Bez limitu czasu pozycja pozostaje OPEN
        res_no_cap = run_symbol_backtest(profile, seq, "PullbackStrategy", max_hold_hours=0.0)
        self.assertEqual(res_no_cap.closed_signals, [])
        self.assertIsNotNone(res_no_cap.open_signal)

        # Z max_hold_hours=1.0 zamyka się po 1.0h (idx=253) po close - half_spread + opłata
        res_cap = run_symbol_backtest(
            profile, seq, "PullbackStrategy", fee_bps=2.0, max_hold_hours=1.0
        )
        self.assertIsNone(res_cap.open_signal)
        self.assertEqual(len(res_cap.closed_signals), 1)
        sig = res_cap.closed_signals[0]
        self.assertTrue(sig.is_time_exit)
        self.assertEqual(sig.outcome, "WIN")
        self.assertEqual(sig.closed_at, hold_bars[-1].time)
        self.assertEqual(sig.resolved_time, hold_bars[-1].time)
        self.assertAlmostEqual(sig.duration_hours or 0.0, 1.0, places=4)
        self.assertEqual(sig.overnight_nights, 0)
        expected_exit = round(hold_bars[-1].close - 0.1, 2)
        self.assertEqual(sig.exit_price, expected_exit)
        risk_pts = abs(sig.entry - sig.stop_loss)
        expected_r = round(((expected_exit - sig.entry) / risk_pts) - ((sig.entry * 4.0 / 10_000.0) / risk_pts), 4)
        self.assertAlmostEqual(sig.pnl_r or 0.0, expected_r, places=4)

        # Jeśli na świecy timeoutu najpierw uderza SL, to SL ma pierwszeństwo przed zamknięciem czasowym
        sl_on_timeout_bar = bar(253, entry_est, entry_est + 0.5, sig.stop_loss - 2.0, entry_est + 1.0, spread=0.2)
        seq_sl = candles + [pullback] + hold_bars[:3] + [sl_on_timeout_bar]
        res_sl_first = run_symbol_backtest(
            profile, seq_sl, "PullbackStrategy", max_hold_hours=1.0
        )
        self.assertEqual(len(res_sl_first.closed_signals), 1)
        sl_sig = res_sl_first.closed_signals[0]
        self.assertFalse(sl_sig.is_time_exit)
        self.assertEqual(sl_sig.outcome, "LOSS")
        self.assertEqual(sl_sig.pnl_r, -1.0)
        self.assertAlmostEqual(sl_sig.duration_hours or 0.0, 1.0, places=4)

        # Weryfikacja raportu tekstowego (--show-trades + blok statystyk)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            print_report([res_cap], "M15", 1, "PullbackStrategy", show_trades=5)
        report_out = buf.getvalue()
        self.assertIn("Intraday (0 nocy):", report_out)
        self.assertIn("Overnight (>=1 n.):", report_out)
        self.assertIn("Kierunek BUY:", report_out)
        self.assertIn("Kierunek SELL:", report_out)
        self.assertIn("(1.0h)", report_out)
        self.assertIn("[TIME]", report_out)

    def test_slow_htf_filters_ema200_and_zero_lookahead(self) -> None:
        from backtesting.htf import compute_h1_bias_series

        t0 = 1_700_002_800  # Wielokrotność 3600s
        h1_candles: list[Candle] = []
        # 210 świec silnego trendu spadkowego -> EMA20 < EMA50 < EMA200, close < EMA200
        for i in range(210):
            close_p = 500.0 - i * 1.0
            h1_candles.append(
                Candle(
                    time=t0 + i * 3600,
                    open=close_p + 0.5,
                    high=close_p + 0.8,
                    low=close_p - 0.5,
                    close=close_p,
                    volume=1000.0,
                    spread=0.1,
                )
            )
        # Krótka korekta wzrostowa (25 świec): EMA20 > EMA50, ale close wciąż poniżej EMA200!
        base = h1_candles[-1].close
        for j in range(25):
            close_p = base + (j + 1) * 1.5
            h1_candles.append(
                Candle(
                    time=t0 + (210 + j) * 3600,
                    open=close_p - 0.5,
                    high=close_p + 0.5,
                    low=close_p - 0.8,
                    close=close_p,
                    volume=1000.0,
                    spread=0.1,
                )
            )

        series_200 = compute_h1_bias_series(h1_candles, "h1_ema200")
        series_50_200 = compute_h1_bias_series(h1_candles, "h1_ema50_200")
        series_20_50_200 = compute_h1_bias_series(h1_candles, "h1_ema20_50_200")

        # Przed 200. świecą H1 wszystkie warianty EMA200 zwracają NEUTRAL
        self.assertTrue(all(b == "NEUTRAL" for b in series_200[:199]))
        self.assertTrue(all(b == "NEUTRAL" for b in series_50_200[:199]))
        self.assertTrue(all(b == "NEUTRAL" for b in series_20_50_200[:199]))

        # Na końcu fazy spadkowej (idx=209): wszystkie zwracają DOWN
        self.assertEqual(series_200[209], "DOWN")
        self.assertEqual(series_50_200[209], "DOWN")
        self.assertEqual(series_20_50_200[209], "DOWN")

        # Podczas krótkiej korekty (idx=-1): EMA20 > EMA50, ale close < EMA200 -> h1_ema20_50_200 daje NEUTRAL!
        closes_all = [c.close for c in h1_candles]
        self.assertGreater(ema_series(closes_all, 20)[-1], ema_series(closes_all, 50)[-1])
        self.assertLess(closes_all[-1], ema_series(closes_all, 200)[-1])
        self.assertEqual(series_200[-1], "DOWN")
        self.assertEqual(series_50_200[-1], "DOWN")
        self.assertEqual(series_20_50_200[-1], "NEUTRAL")

        # Test zero lookahead: zmiana niezamkniętej świecy H1 #209 nie może wpłynąć na wcześniejszy M15
        target_h1_open = h1_candles[209].time
        m15_bars = [
            Candle(time=target_h1_open + 1800, open=290.0, high=291.0, low=289.0, close=290.0, volume=50.0, spread=0.1),  # [30m, 45m) -> przed zamknięciem H1 #209
            Candle(time=target_h1_open + 2700, open=290.0, high=291.0, low=289.0, close=290.0, volume=50.0, spread=0.1),  # [45m, 60m) -> dokładnie koniec H1 #209
        ]
        mutated_h1 = list(h1_candles)
        mutated_h1[209] = Candle(
            time=mutated_h1[209].time,
            open=9999.0,
            high=9999.0,
            low=9999.0,
            close=9999.0,
            volume=1000.0,
            spread=0.1,
        )
        orig_early = align_h1_biases_to_candles([m15_bars[0]], "M15", h1_candles, "h1_ema20_50_200")
        mut_early = align_h1_biases_to_candles([m15_bars[0]], "M15", mutated_h1, "h1_ema20_50_200")
        self.assertEqual(orig_early, mut_early)
        self.assertEqual(
            align_h1_biases_to_candles(m15_bars, "M15", h1_candles, "h1_ema20_50_200"),
            ["DOWN", "DOWN"],
        )
        self.assertEqual(
            align_h1_biases_to_candles(m15_bars, "M15", mutated_h1, "h1_ema20_50_200"),
            ["DOWN", "UP"],
        )

    def test_eod_close_utc_guarantees_zero_nights_and_swap_bps_adjusts_pnl_r(self) -> None:
        from datetime import datetime, timezone

        profile = MarketProfile(
            symbol="GOLD",
            max_spread=25.0,
            digits=2,
            risk_reward=3.0,
            sl_atr_mult=2.25,
            atr_sl_multiplier=2.25,
            timezone="UTC",
            session_start="07:00",
            session_end="20:00",
            session_weekdays=(0, 1, 2, 3, 4),
        )
        # Ostatnia świeca warmup/pullback wypada w środę 2026-12-02 o 18:00 UTC
        t_pullback = int(datetime(2026, 12, 2, 18, 0, tzinfo=timezone.utc).timestamp())
        t_start = t_pullback - (249 * 900)

        def mk_m15(ts: int, open_p: float, high_p: float, low_p: float, close_p: float, spread: float = 0.2) -> Candle:
            return Candle(
                time=ts,
                open=round(open_p, 2),
                high=round(high_p, 2),
                low=round(low_p, 2),
                close=round(close_p, 2),
                volume=200.0,
                spread=spread,
                is_closed=True,
            )

        candles: list[Candle] = []
        price = 2500.0
        for i in range(249):
            open_p = price
            close_p = price + (0.6 if i % 4 != 3 else -0.4)
            candles.append(
                mk_m15(
                    t_start + i * 900,
                    open_p,
                    max(open_p, close_p) + 0.3,
                    min(open_p, close_p) - 0.3,
                    close_p,
                    spread=0.1,
                )
            )
            price = close_p

        ema20_val = ema_series([c.close for c in candles], 20)[-1]
        pullback = mk_m15(t_pullback, ema20_val + 0.1, ema20_val + 0.5, ema20_val - 0.1, ema20_val + 0.4, spread=0.2)
        entry_est = round(pullback.close + 0.1, 2)

        # Świece co 30 min (dla zwięzłości) przez noc aż do 2026-12-04 02:00 UTC (2 noce 22:00 UTC)
        # Cena pozostaje między SL a TP, aż osiąga TP dopiero 2026-12-04 00:00 UTC
        after_bars: list[Candle] = []
        curr_ts = t_pullback + 900
        t_tp = int(datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc).timestamp())
        while curr_ts < t_tp:
            after_bars.append(
                mk_m15(curr_ts, entry_est, entry_est + 0.6, entry_est - 0.2, entry_est + 0.5, spread=0.2)
            )
            curr_ts += 900
        # Świeca wybijająca TP na 2026-12-04 00:00 UTC (przekroczone 2 noce: 12-02 22:00 i 12-03 22:00)
        after_bars.append(
            mk_m15(t_tp, entry_est + 0.5, entry_est + 200.0, entry_est, entry_est + 150.0, spread=0.2)
        )
        seq = candles + [pullback] + after_bars

        # 1. --eod-close-utc 21:30 zamyka pozycję 2026-12-02 o 21:30 UTC (przed 22:00 UTC -> 0 nocy!)
        res_eod = run_symbol_backtest(
            profile,
            seq,
            "PullbackStrategy",
            fee_bps=1.0,
            eod_close_utc="21:30",
            swap_bps_buy=5.0,
        )
        self.assertEqual(len(res_eod.closed_signals), 1)
        eod_sig = res_eod.closed_signals[0]
        self.assertTrue(eod_sig.is_time_exit)
        self.assertEqual(
            eod_sig.closed_at,
            int(datetime(2026, 12, 2, 21, 30, tzinfo=timezone.utc).timestamp()),
        )
        self.assertEqual(eod_sig.overnight_nights, 0)

        # 2. Bez EOD: pozycja przetrzymuje 2 noce (12-02 22:00 i 12-03 22:00) -> sprawdzamy --swap-bps-buy
        res_no_swap = run_symbol_backtest(profile, seq, "PullbackStrategy", fee_bps=0.0)
        res_pos_cost_swap = run_symbol_backtest(
            profile, seq, "PullbackStrategy", fee_bps=0.0, swap_bps_buy=2.5, swap_bps_sell=-99.0
        )
        res_credit_swap = run_symbol_backtest(
            profile, seq, "PullbackStrategy", fee_bps=0.0, swap_bps_buy=-1.5
        )
        self.assertEqual(len(res_no_swap.closed_signals), 1)
        sig_base = res_no_swap.closed_signals[0]
        sig_cost = res_pos_cost_swap.closed_signals[0]
        sig_credit = res_credit_swap.closed_signals[0]

        self.assertEqual(sig_base.signal, "BUY")
        self.assertEqual(sig_base.overnight_nights, 2)
        self.assertEqual(sig_base.pnl_r, 3.0)

        risk_pts = abs(sig_base.entry - sig_base.stop_loss)
        expected_cost_r = (sig_base.entry * (2 * 2.5 / 10_000.0)) / risk_pts
        expected_credit_r = (sig_base.entry * (2 * -1.5 / 10_000.0)) / risk_pts
        self.assertAlmostEqual(sig_cost.pnl_r or 0.0, round(3.0 - expected_cost_r, 4), places=4)
        self.assertAlmostEqual(sig_credit.pnl_r or 0.0, round(3.0 - expected_credit_r, 4), places=4)
        self.assertGreater(sig_credit.pnl_r or 0.0, 3.0)


class DualProfileV032Tests(unittest.TestCase):
    def test_h1_warmup_250_bars_and_independent_dual_trackers(self) -> None:
        import asyncio
        from datetime import datetime, timezone

        # Wtorek 2026-12-08 17:00 UTC (po 16:00 UTC -> A-INTRADAY poza sesją, B-SWING w sesji!)
        t_1700 = int(datetime(2026, 12, 8, 17, 0, tzinfo=timezone.utc).timestamp())
        t_1400 = int(datetime(2026, 12, 8, 14, 0, tzinfo=timezone.utc).timestamp())
        t_2130 = int(datetime(2026, 12, 8, 21, 30, tzinfo=timezone.utc).timestamp())
        t_next_1000 = int(datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc).timestamp())

        def make_uptrend_m15(end_ts: int, count: int = 250) -> list[Candle]:
            bars: list[Candle] = []
            price = 2500.0
            start_ts = end_ts - (count * 900)
            for i in range(count):
                open_p = price
                close_p = price + (0.6 if i % 4 != 3 else -0.4)
                bars.append(
                    Candle(
                        time=start_ts + i * 900,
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
            return bars

        warmup_m15 = make_uptrend_m15(t_1400, count=250)
        ema20_init = ema_series([c.close for c in warmup_m15], 20)[-1]

        # 250 zamkniętych świec H1 w silnym trendzie wzrostowym -> h1_ema20_50_200 = UP od razu po starcie
        h1_start = (t_1400 - (t_1400 % 3600)) - 255 * 3600
        h1_candles = [
            Candle(
                time=h1_start + i * 3600,
                open=round(2200.0 + i * 1.2, 2),
                high=round(2201.0 + i * 1.2, 2),
                low=round(2199.5 + i * 1.2, 2),
                close=round(2200.8 + i * 1.2, 2),
                volume=1000.0,
                spread=0.2,
                is_closed=True,
            )
            for i in range(260)
        ]

        latest_queue: list[list[Candle]] = []

        class DualFeed:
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
                    return list(h1_candles[:250])
                return list(warmup_m15)

            async def fetch_latest(
                self, symbol: str, timeframe: str | None = None
            ) -> list[Candle]:
                if timeframe == "H1":
                    return [h1_candles[-1]]
                if symbol == "GOLD" and latest_queue:
                    return latest_queue.pop(0)
                return [warmup_m15[-1]]

        engine = StrategyEngine(config_path=get_resource_path("config/markets.yaml"))
        feed = DualFeed()
        engine._build_feed = lambda _tf: feed  # type: ignore[method-assign]

        asyncio.run(engine.initialize())
        self.assertTrue(feed.h1_counts and feed.h1_counts[0] >= 250)
        init_overview = engine.get_overview()
        self.assertEqual(init_overview["GOLD"]["htf_bias"], "UP")
        self.assertEqual(init_overview["GOLD"]["profile_risk_rewards"], [2.0, 3.0])
        self.assertEqual(init_overview["GOLD"]["active_risk_rewards"], [])
        self.assertEqual(init_overview["US500"]["profile_risk_rewards"], [2.0])

        # Krok 1 (14:00 UTC): oba profile otwierają BUY? Sprawdźmy najpierw 17:00 UTC (po 16:00 -> TYLKO B-SWING!)
        pb_1700 = Candle(
            time=t_1700,
            open=round(ema20_init + 0.1, 2),
            high=round(ema20_init + 0.5, 2),
            low=round(ema20_init - 0.1, 2),
            close=round(ema20_init + 0.4, 2),
            volume=200.0,
            spread=0.1,
            is_closed=True,
        )
        latest_queue.append([pb_1700])
        _, changed_1700 = asyncio.run(engine.step_all())
        self.assertEqual(len(changed_1700), 1)
        self.assertEqual(changed_1700[0].profile_id, "B-SWING")
        self.assertEqual(changed_1700[0].risk_reward, 3.0)
        self.assertEqual(engine.get_overview()["GOLD"]["active_risk_rewards"], [3.0])

        # Krok 2 (następnego dnia o 10:00 UTC): B-SWING wciąż OPEN, ale A-INTRADAY (niezależny tracker!) otwiera BUY
        # Budujemy łagodną konsolidację M15 (wzrost łączny ~1 pkt < TP B-SWING ~6.75 pkt)
        mid_bars: list[Candle] = []
        base_px = pb_1700.close
        for k in range(1, 68):
            ts_k = t_1700 + k * 900
            if ts_k >= t_next_1000:
                break
            open_k = base_px
            close_k = base_px + (0.08 if k % 2 == 0 else -0.05)
            mid_bars.append(
                Candle(
                    time=ts_k,
                    open=round(open_k, 2),
                    high=round(max(open_k, close_k) + 0.15, 2),
                    low=round(min(open_k, close_k) - 0.15, 2),
                    close=round(close_k, 2),
                    volume=200.0,
                    spread=0.1,
                    is_closed=True,
                )
            )
            base_px = close_k

        seq_before_10 = warmup_m15 + [pb_1700] + mid_bars
        ema20_next = ema_series([c.close for c in seq_before_10], 20)[-1]
        pb_next_1000 = Candle(
            time=t_next_1000,
            open=round(ema20_next + 0.05, 2),
            high=round(ema20_next + 0.45, 2),
            low=round(ema20_next - 0.1, 2),
            close=round(ema20_next + 0.35, 2),
            volume=200.0,
            spread=0.1,
            is_closed=True,
        )
        latest_queue.append(mid_bars + [pb_next_1000])
        _, changed_next = asyncio.run(engine.step_all())

        # B-SWING nadal jest OPEN w swoim trackerze, a mimo to A-INTRADAY otwiera własny sygnał BUY!
        b_open_before_eod = engine._trackers["GOLD:B-SWING"].get_open_signal("GOLD")
        self.assertIsNotNone(b_open_before_eod)
        a_entries = [s for s in changed_next if s.profile_id == "A-INTRADAY"]
        self.assertEqual(len(a_entries), 1)
        self.assertEqual(a_entries[0].signal, "BUY")
        self.assertEqual(a_entries[0].risk_reward, 2.0)
        self.assertEqual(engine.get_overview()["GOLD"]["active_risk_rewards"], [2.0, 3.0])

        # Krok 3 (2026-12-09 21:30 UTC): zamyka się WYŁĄCZNIE A-INTRADAY (EOD 21:30 UTC), B-SWING nadal OPEN!
        t_next_2130 = int(datetime(2026, 12, 9, 21, 30, tzinfo=timezone.utc).timestamp())
        eod_bar = Candle(
            time=t_next_2130,
            open=round(pb_next_1000.close, 2),
            high=round(pb_next_1000.close + 0.8, 2),
            low=round(pb_next_1000.close - 0.2, 2),
            close=round(pb_next_1000.close + 0.6, 2),
            volume=200.0,
            spread=0.1,
            is_closed=True,
        )
        latest_queue.append([eod_bar])
        _, changed_eod = asyncio.run(engine.step_all())
        self.assertEqual(len(changed_eod), 1)
        self.assertEqual(changed_eod[0].profile_id, "A-INTRADAY")
        self.assertTrue(changed_eod[0].is_time_exit)
        self.assertNotEqual(changed_eod[0].outcome, "OPEN")

        # Weryfikacja w dzienniku: A-INTRADAY zamknięty, B-SWING nadal OPEN
        log = engine.get_signal_log(limit=10)
        log_by_pid = {item["profile_id"]: item for item in log}
        self.assertNotEqual(log_by_pid["A-INTRADAY"]["outcome"], "OPEN")
        self.assertEqual(log_by_pid["B-SWING"]["outcome"], "OPEN")
        self.assertEqual(engine.get_overview()["GOLD"]["active_risk_rewards"], [3.0])
        # Nieużywana zmienna t_2130 dla czytelności zakresu czasu
        self.assertGreater(t_next_2130, t_2130)

    def test_email_formats_single_a_single_b_combined_ab_dedup_and_no_glued_header(self) -> None:
        import asyncio
        from unittest.mock import MagicMock, patch

        settings = EmailSettings(
            enabled=True,
            smtp_host="smtp.gmail.com",
            smtp_port=465,
            smtp_user="sender@gmail.com",
            smtp_app_password="app-secret-password",
            email_to="alerts@gmail.com",
            max_per_day=20,
        )
        notifier = EmailNotifier(settings)
        prof_a = MarketProfile(
            symbol="GOLD",
            digits=2,
            risk_reward=2.0,
            signals_enabled=True,
            profile_id="A-INTRADAY",
            profile_label="A — INTRADAY",
            eod_close_utc="21:30",
        )
        prof_b = MarketProfile(
            symbol="GOLD",
            digits=2,
            risk_reward=3.0,
            signals_enabled=True,
            profile_id="B-SWING",
            profile_label="B — SWING",
            eod_close_utc=None,
        )

        sig_a = SignalLogEntry(
            id="GOLD-A-INTRADAY-1796742000-BUY",
            time=1_796_742_000,
            symbol="GOLD",
            strategy="PullbackStrategy",
            signal="BUY",
            entry=2650.0,
            stop_loss=2640.0,
            take_profit=2670.0,
            risk_reward=2.0,
            confidence=0.82,
            reason="Odbicie wzrostowe",
            profile_id="A-INTRADAY",
            profile_label="A — INTRADAY",
            eod_close_utc="21:30",
            sl_pct=0.38,
            tp_pct=0.75,
        )
        sig_b = SignalLogEntry(
            id="GOLD-B-SWING-1796742000-BUY",
            time=1_796_742_000,
            symbol="GOLD",
            strategy="PullbackStrategy",
            signal="BUY",
            entry=2650.0,
            stop_loss=2640.0,
            take_profit=2680.0,
            risk_reward=3.0,
            confidence=0.82,
            reason="Odbicie wzrostowe",
            profile_id="B-SWING",
            profile_label="B — SWING",
            eod_close_utc=None,
            sl_pct=0.38,
            tp_pct=1.13,
        )

        # 1. Tylko Profil A
        msg_a = notifier.format_signal_email(sig_a, prof_a, "UP", "M15")
        self.assertEqual(msg_a["Subject"], "[GABTRADE][A-INTRADAY] GOLD BUY (M15 | H1:UP)")
        plain_a = msg_a.get_body(preferencelist=("plain",)).get_content()
        html_a = msg_a.get_body(preferencelist=("html",)).get_content()
        self.assertIn(
            "TYP: A — INTRADAY | Cel 1:2.00 | Zamknij najpóźniej o 21:30 UTC (0 nocy / bez swapu)",
            plain_a,
        )
        self.assertIn("Zamknij najpóźniej o 21:30 UTC", html_a)
        # Brak sklejonego BUYM15 w HTML (ani po usunięciu tagów HTML)
        import re

        stripped_a = re.sub(r"<[^>]+>", "", html_a)
        self.assertNotIn("BUYM15", stripped_a)

        # 2. Tylko Profil B
        msg_b = notifier.format_signal_email(sig_b, prof_b, "DOWN", "M15")
        self.assertEqual(msg_b["Subject"], "[GABTRADE][B-SWING] GOLD BUY (M15 | H1:DOWN)")
        plain_b = msg_b.get_body(preferencelist=("plain",)).get_content()
        html_b = msg_b.get_body(preferencelist=("html",)).get_content()
        self.assertIn(
            "TYP: B — SWING | Cel 1:3.00 | Horyzont 1–3 dni (możliwy overnight — sprawdź swap w xStation)",
            plain_b,
        )
        self.assertIn("Horyzont 1–3 dni", html_b)

        # 3. Zbiorczy A+B (1 wysyłka zamiast 2 + deduplikacja)
        with patch("engine.email_notifier.smtplib.SMTP_SSL") as mock_ssl:
            smtp_inst = MagicMock()
            mock_ssl.return_value.__enter__.return_value = smtp_inst

            sent_count = asyncio.run(
                notifier.notify_signal_batch(
                    [
                        (sig_a, prof_a, "UP", "M15"),
                        (sig_b, prof_b, "UP", "M15"),
                    ]
                )
            )
            self.assertEqual(sent_count, 1)
            self.assertEqual(smtp_inst.send_message.call_count, 1)

            combined_msg = smtp_inst.send_message.call_args[0][0]
            self.assertEqual(
                combined_msg["Subject"],
                "[GABTRADE][A+B] GOLD BUY (M15 | H1:UP)",
            )
            plain_ab = combined_msg.get_body(preferencelist=("plain",)).get_content()
            html_ab = combined_msg.get_body(preferencelist=("html",)).get_content()
            self.assertIn("WARIANT A — INTRADAY", plain_ab)
            self.assertIn("WARIANT B — SWING", plain_ab)
            self.assertIn("+0.75%", plain_ab)
            self.assertIn("+1.13%", plain_ab)
            self.assertIn("WARIANT A — INTRADAY", html_ab)
            self.assertIn("WARIANT B — SWING", html_ab)
            self.assertNotIn("BUYM15", re.sub(r"<[^>]+>", "", html_ab))

            # Ponowna wysyłka tego samego batcha A+B zostaje zdeduplikowana
            dup_count = asyncio.run(
                notifier.notify_signal_batch(
                    [
                        (sig_a, prof_a, "UP", "M15"),
                        (sig_b, prof_b, "UP", "M15"),
                    ]
                )
            )
            self.assertEqual(dup_count, 0)
            self.assertEqual(smtp_inst.send_message.call_count, 1)

            # Deduplikacja per profil przy wysyłkach pojedynczych dla nowej świecy
            sig_a2 = SignalLogEntry(
                id="GOLD-A-INTRADAY-1796745600-BUY",
                time=1_796_745_600,
                symbol="GOLD",
                strategy="PullbackStrategy",
                signal="BUY",
                entry=2655.0,
                stop_loss=2645.0,
                take_profit=2675.0,
                risk_reward=2.0,
                confidence=0.82,
                reason="test",
                profile_id="A-INTRADAY",
                sl_pct=0.38,
                tp_pct=0.75,
            )
            sig_b2 = SignalLogEntry(
                id="GOLD-B-SWING-1796745600-BUY",
                time=1_796_745_600,
                symbol="GOLD",
                strategy="PullbackStrategy",
                signal="BUY",
                entry=2655.0,
                stop_loss=2645.0,
                take_profit=2685.0,
                risk_reward=3.0,
                confidence=0.82,
                reason="test",
                profile_id="B-SWING",
                sl_pct=0.38,
                tp_pct=1.13,
            )
            self.assertTrue(asyncio.run(notifier.notify_signal(sig_a2, prof_a, "UP", "M15")))
            self.assertFalse(asyncio.run(notifier.notify_signal(sig_a2, prof_a, "UP", "M15")))
            # B-SWING dla tego samego timestampu nie jest blokowane przez A-INTRADAY
            self.assertTrue(asyncio.run(notifier.notify_signal(sig_b2, prof_b, "UP", "M15")))
            self.assertEqual(smtp_inst.send_message.call_count, 3)


class PersistentDaemonV033Tests(unittest.TestCase):
    @staticmethod
    def _email_settings(max_per_day: int = 20) -> EmailSettings:
        return EmailSettings(
            enabled=True,
            smtp_host="smtp.gmail.com",
            smtp_port=465,
            smtp_user="sender@gmail.com",
            smtp_app_password="app-secret-password",
            email_to="alerts@gmail.com",
            max_per_day=max_per_day,
            notify_close=True,
        )

    @staticmethod
    def _build_uptrend_m15(end_ts: int, count: int = 260, base_price: float = 2500.0) -> list[Candle]:
        bars: list[Candle] = []
        price = base_price
        start_ts = end_ts - (count * 900)
        for i in range(count):
            open_p = price
            close_p = price + (0.6 if i % 4 != 3 else -0.4)
            bars.append(
                Candle(
                    time=start_ts + i * 900,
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
        return bars

    @staticmethod
    def _build_uptrend_h1(end_ts: int, count: int = 260) -> list[Candle]:
        h1_start = (end_ts - (end_ts % 3600)) - count * 3600
        return [
            Candle(
                time=h1_start + i * 3600,
                open=round(2200.0 + i * 1.2, 2),
                high=round(2201.0 + i * 1.2, 2),
                low=round(2199.5 + i * 1.2, 2),
                close=round(2200.8 + i * 1.2, 2),
                volume=1000.0,
                spread=0.2,
                is_closed=True,
            )
            for i in range(count)
        ]

    def test_persist_open_dual_profiles_and_restore_after_restart(self) -> None:
        import asyncio
        from datetime import datetime, timezone
        from unittest.mock import MagicMock, patch

        # Wtorek 2026-12-08 14:00 UTC -> w sesji zarówno A-INTRADAY (<=16:00), jak i B-SWING (<=20:00)
        t_1400 = int(datetime(2026, 12, 8, 14, 0, tzinfo=timezone.utc).timestamp())
        warmup_m15 = self._build_uptrend_m15(t_1400, count=250)
        ema20_val = ema_series([c.close for c in warmup_m15], 20)[-1]
        pb_1400 = Candle(
            time=t_1400,
            open=round(ema20_val + 0.1, 2),
            high=round(ema20_val + 0.5, 2),
            low=round(ema20_val - 0.1, 2),
            close=round(ema20_val + 0.4, 2),
            volume=200.0,
            spread=0.1,
            is_closed=True,
        )
        # Świeca po wejściu w zakresie SL/TP (brak rozliczenia)
        hold_1415 = Candle(
            time=t_1400 + 900,
            open=pb_1400.close,
            high=pb_1400.close + 0.3,
            low=pb_1400.close - 0.2,
            close=pb_1400.close + 0.1,
            volume=200.0,
            spread=0.1,
            is_closed=True,
        )
        h1_candles = self._build_uptrend_h1(t_1400 + 3600, count=260)

        class FeedRun1:
            mode = "binance"
            timeframe = "M15"
            poll_interval_sec = 3.0

            async def fetch_initial_history(self, symbol: str, count: int = 150, timeframe: str | None = None) -> list[Candle]:
                return list(h1_candles[:255] if timeframe == "H1" else warmup_m15)

            async def fetch_latest(self, symbol: str, timeframe: str | None = None) -> list[Candle]:
                return [h1_candles[-1]] if timeframe == "H1" else [warmup_m15[-1]]

            async def fetch_history_range(self, symbol: str, start_sec: int, end_sec: int, timeframe: str | None = None) -> list[Candle]:
                src = h1_candles if timeframe == "H1" else warmup_m15
                return [c for c in src if start_sec <= c.time <= end_sec]

        class FeedRun2:
            mode = "binance"
            timeframe = "M15"
            poll_interval_sec = 3.0

            async def fetch_initial_history(self, symbol: str, count: int = 150, timeframe: str | None = None) -> list[Candle]:
                return list(h1_candles if timeframe == "H1" else (warmup_m15 + [pb_1400, hold_1415]))

            async def fetch_latest(self, symbol: str, timeframe: str | None = None) -> list[Candle]:
                return [h1_candles[-1]] if timeframe == "H1" else [hold_1415]

            async def fetch_history_range(self, symbol: str, start_sec: int, end_sec: int, timeframe: str | None = None) -> list[Candle]:
                src = h1_candles if timeframe == "H1" else (warmup_m15 + [pb_1400, hold_1415])
                return [c for c in src if start_sec <= c.time <= end_sec]

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "daemon.db"
            with patch("engine.email_notifier.smtplib.SMTP_SSL") as mock_ssl:
                smtp_inst = MagicMock()
                mock_ssl.return_value.__enter__.return_value = smtp_inst

                # Run 1: otwiera oba profile A-INTRADAY i B-SWING i zapisuje je jako OPEN w SQLite
                store1 = CandleStore(db_path=db_path)
                notifier1 = EmailNotifier(self._email_settings(), store=store1)
                engine1 = StrategyEngine(
                    config_path=get_resource_path("config/markets.yaml"),
                    email_notifier=notifier1,
                    store=store1,
                )
                feed1 = FeedRun1()
                engine1._build_feed = lambda _tf: feed1  # type: ignore[method-assign]
                asyncio.run(engine1.initialize())

                feed1.fetch_latest = lambda symbol, timeframe=None: asyncio.sleep(0, result=[h1_candles[-1]] if timeframe == "H1" else [pb_1400])  # type: ignore[method-assign]
                _, changed1 = asyncio.run(engine1.step_all())
                self.assertEqual({s.profile_id for s in changed1}, {"A-INTRADAY", "B-SWING"})
                self.assertEqual(smtp_inst.send_message.call_count, 1)  # Zbiorczy [A+B]

                open_in_db = store1.load_open_tracked_signals()
                self.assertEqual(len(open_in_db), 2)
                self.assertEqual({s.profile_id for s in open_in_db}, {"A-INTRADAY", "B-SWING"})
                store1.close()

                # Run 2 ("restart" silnika): odtwarza oba OPEN z SQLite; brak maili bo nadal w zakresie
                store2 = CandleStore(db_path=db_path)
                notifier2 = EmailNotifier(self._email_settings(), store=store2)
                engine2 = StrategyEngine(
                    config_path=get_resource_path("config/markets.yaml"),
                    email_notifier=notifier2,
                    store=store2,
                )
                engine2._build_feed = lambda _tf: FeedRun2()  # type: ignore[method-assign]
                asyncio.run(engine2.initialize())

                self.assertIsNotNone(engine2._trackers["GOLD:A-INTRADAY"].get_open_signal("GOLD"))
                self.assertIsNotNone(engine2._trackers["GOLD:B-SWING"].get_open_signal("GOLD"))
                self.assertEqual(len(engine2.get_signal_log(limit=50)), 2)
                self.assertEqual(smtp_inst.send_message.call_count, 1)  # Brak dodatkowych maili!
                store2.close()

    def test_overnight_gap_recovery_tp_sends_single_update_noc_and_range_stays_open(self) -> None:
        import asyncio
        from datetime import date, datetime, timezone
        from unittest.mock import MagicMock, patch

        # Wtorek 2026-12-08 17:00 UTC (B-SWING otwarty)
        t_open = int(datetime(2026, 12, 8, 17, 0, tzinfo=timezone.utc).timestamp())
        # Noc 2026-12-09 02:00 UTC -> B-SWING uderza w TP
        t_tp = int(datetime(2026, 12, 9, 2, 0, tzinfo=timezone.utc).timestamp())
        t_now = int(datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc).timestamp())

        warmup_m15 = self._build_uptrend_m15(t_open, count=260)
        h1_candles = self._build_uptrend_h1(t_now + 3600, count=270)

        # W trakcie nocy jedna ze świec jest bardzo wysoka (wybija TP=2690.0), ale wcześniej w zakresie
        in_range_bars = [
            Candle(
                time=t_open + i * 900,
                open=2650.0,
                high=2654.0,
                low=2648.0,
                close=2652.0,
                volume=200.0,
                spread=0.1,
                is_closed=True,
            )
            for i in range(1, 20)
        ]
        tp_bar = Candle(
            time=t_tp,
            open=2652.0,
            high=2695.0,
            low=2651.0,
            close=2692.0,
            volume=300.0,
            spread=0.1,
            is_closed=True,
        )
        post_bars = [
            Candle(
                time=t_tp + i * 900,
                open=2692.0,
                high=2693.0,
                low=2690.0,
                close=2691.0,
                volume=200.0,
                spread=0.1,
                is_closed=True,
            )
            for i in range(1, 25)
        ]

        class GapFeed:
            mode = "binance"
            timeframe = "M15"
            poll_interval_sec = 3.0

            def __init__(self, m15_seq: list[Candle]) -> None:
                self._m15 = m15_seq

            async def fetch_initial_history(self, symbol: str, count: int = 150, timeframe: str | None = None) -> list[Candle]:
                return list(h1_candles if timeframe == "H1" else self._m15[-count:])

            async def fetch_latest(self, symbol: str, timeframe: str | None = None) -> list[Candle]:
                return [h1_candles[-1]] if timeframe == "H1" else [self._m15[-1]]

            async def fetch_history_range(self, symbol: str, start_sec: int, end_sec: int, timeframe: str | None = None) -> list[Candle]:
                src = h1_candles if timeframe == "H1" else self._m15
                return [c for c in src if start_sec <= c.time <= end_sec]

        open_swing = SignalLogEntry(
            id=f"GOLD-B-SWING-{t_open}-BUY",
            time=t_open,
            symbol="GOLD",
            strategy="PullbackStrategy",
            signal="BUY",
            entry=2650.0,
            stop_loss=2640.0,
            take_profit=2680.0,
            risk_reward=3.0,
            confidence=0.85,
            reason="Odbicie wzrostowe",
            profile_id="B-SWING",
            profile_label="B — SWING",
            eod_close_utc=None,
            sl_pct=0.38,
            tp_pct=1.13,
        )

        # Przypadek A: cena zostaje w zakresie -> B-SWING pozostaje OPEN i brak maila
        with tempfile.TemporaryDirectory() as tmpdir_range:
            db_range = Path(tmpdir_range) / "range.db"
            with CandleStore(db_path=db_range) as store_r:
                store_r.upsert_candles("GOLD", "M15", warmup_m15)
                store_r.upsert_tracked_signal(open_swing)
                with patch("engine.email_notifier.smtplib.SMTP_SSL") as mock_ssl:
                    smtp_inst = MagicMock()
                    mock_ssl.return_value.__enter__.return_value = smtp_inst
                    notifier_r = EmailNotifier(
                        self._email_settings(),
                        utc_date_provider=lambda: date(2026, 12, 9),
                        store=store_r,
                    )
                    engine_r = StrategyEngine(
                        config_path=get_resource_path("config/markets.yaml"),
                        email_notifier=notifier_r,
                        store=store_r,
                    )
                    seq_r = warmup_m15 + in_range_bars
                    engine_r._build_feed = lambda _tf: GapFeed(seq_r)  # type: ignore[method-assign]
                    asyncio.run(engine_r.initialize())

                    self.assertEqual(smtp_inst.send_message.call_count, 0)
                    still_open = store_r.load_open_tracked_signals()
                    self.assertEqual(len(still_open), 1)
                    self.assertEqual(still_open[0].outcome, "OPEN")

        # Przypadek B: B-SWING w nocy trafia TP -> zmienia status na WIN, wysyła 1 mail [UPDATE - NOC],
        # a drugi restart NIE duplikuje tego maila!
        with tempfile.TemporaryDirectory() as tmpdir_tp:
            db_tp = Path(tmpdir_tp) / "tp.db"
            seq_tp = warmup_m15 + in_range_bars + [tp_bar] + post_bars
            fixed_day = date(2026, 12, 9)

            with patch("engine.email_notifier.smtplib.SMTP_SSL") as mock_ssl:
                smtp_inst = MagicMock()
                mock_ssl.return_value.__enter__.return_value = smtp_inst

                # Restart 1 po nocy
                with CandleStore(db_path=db_tp) as store1:
                    store1.upsert_candles("GOLD", "M15", warmup_m15)
                    store1.upsert_tracked_signal(open_swing)
                    notifier1 = EmailNotifier(
                        self._email_settings(),
                        utc_date_provider=lambda: fixed_day,
                        store=store1,
                    )
                    engine1 = StrategyEngine(
                        config_path=get_resource_path("config/markets.yaml"),
                        email_notifier=notifier1,
                        store=store1,
                    )
                    engine1._build_feed = lambda _tf: GapFeed(seq_tp)  # type: ignore[method-assign]
                    asyncio.run(engine1.initialize())

                    self.assertEqual(smtp_inst.send_message.call_count, 1)
                    sent_msg = smtp_inst.send_message.call_args[0][0]
                    self.assertEqual(
                        sent_msg["Subject"],
                        "[GABTRADE][UPDATE - NOC][B-SWING] GOLD BUY zamknięty: WIN (+3.00R)",
                    )
                    plain_body = sent_msg.get_body(preferencelist=("plain",)).get_content()
                    self.assertIn("2650.00", plain_body)
                    self.assertIn("2680.00", plain_body)
                    self.assertIn("Slot profilu B-SWING jest znów wolny", plain_body)

                    self.assertEqual(store1.load_open_tracked_signals(), [])
                    closed_rows = store1.load_recent_closed_tracked_signals(limit=10)
                    self.assertEqual(len(closed_rows), 1)
                    self.assertEqual(closed_rows[0].outcome, "WIN")
                    self.assertEqual(closed_rows[0].closed_at, t_tp)
                    self.assertEqual(closed_rows[0].exit_price, 2680.0)
                    self.assertEqual(closed_rows[0].pnl_r, 3.0)
                    self.assertIsNone(engine1._trackers["GOLD:B-SWING"].get_open_signal("GOLD"))

                # Restart 2: brak ponownego maila, licznik sent_today pamiętany z SQLite
                with CandleStore(db_path=db_tp) as store2:
                    notifier2 = EmailNotifier(
                        self._email_settings(),
                        utc_date_provider=lambda: fixed_day,
                        store=store2,
                    )
                    self.assertEqual(notifier2.get_status()["sent_today"], 1)
                    engine2 = StrategyEngine(
                        config_path=get_resource_path("config/markets.yaml"),
                        email_notifier=notifier2,
                        store=store2,
                    )
                    engine2._build_feed = lambda _tf: GapFeed(seq_tp)  # type: ignore[method-assign]
                    asyncio.run(engine2.initialize())

                    self.assertEqual(smtp_inst.send_message.call_count, 1)  # Nadal 1!
                    self.assertEqual(notifier2.get_status()["sent_today"], 1)

    def test_intraday_eod_close_2130_utc_during_gap_sets_eod_close_and_sends_status_email(self) -> None:
        import asyncio
        from datetime import date, datetime, timezone
        from unittest.mock import MagicMock, patch

        t_open = int(datetime(2026, 12, 8, 14, 0, tzinfo=timezone.utc).timestamp())
        t_2130 = int(datetime(2026, 12, 8, 21, 30, tzinfo=timezone.utc).timestamp())
        t_next = int(datetime(2026, 12, 9, 7, 0, tzinfo=timezone.utc).timestamp())

        warmup_m15 = self._build_uptrend_m15(t_open, count=260)
        h1_candles = self._build_uptrend_h1(t_next + 3600, count=270)

        gap_bars: list[Candle] = []
        ts = t_open + 900
        while ts <= t_next:
            close_px = 2655.0 if ts == t_2130 else 2652.0
            gap_bars.append(
                Candle(
                    time=ts,
                    open=2651.0,
                    high=2656.0,
                    low=2649.0,
                    close=close_px,
                    volume=200.0,
                    spread=0.2,
                    is_closed=True,
                )
            )
            ts += 900
        full_seq = warmup_m15 + gap_bars

        class EodGapFeed:
            mode = "binance"
            timeframe = "M15"
            poll_interval_sec = 3.0

            async def fetch_initial_history(self, symbol: str, count: int = 150, timeframe: str | None = None) -> list[Candle]:
                return list(h1_candles if timeframe == "H1" else full_seq[-count:])

            async def fetch_latest(self, symbol: str, timeframe: str | None = None) -> list[Candle]:
                return [h1_candles[-1]] if timeframe == "H1" else [full_seq[-1]]

            async def fetch_history_range(self, symbol: str, start_sec: int, end_sec: int, timeframe: str | None = None) -> list[Candle]:
                src = h1_candles if timeframe == "H1" else full_seq
                return [c for c in src if start_sec <= c.time <= end_sec]

        open_intraday = SignalLogEntry(
            id=f"GOLD-A-INTRADAY-{t_open}-BUY",
            time=t_open,
            symbol="GOLD",
            strategy="PullbackStrategy",
            signal="BUY",
            entry=2650.0,
            stop_loss=2640.0,
            take_profit=2670.0,
            risk_reward=2.0,
            confidence=0.82,
            reason="Odbicie wzrostowe",
            profile_id="A-INTRADAY",
            profile_label="A — INTRADAY",
            eod_close_utc="21:30",
            sl_pct=0.38,
            tp_pct=0.75,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "eod.db"
            with CandleStore(db_path=db_path) as store:
                store.upsert_candles("GOLD", "M15", warmup_m15)
                store.upsert_tracked_signal(open_intraday)

                with patch("engine.email_notifier.smtplib.SMTP_SSL") as mock_ssl:
                    smtp_inst = MagicMock()
                    mock_ssl.return_value.__enter__.return_value = smtp_inst
                    notifier = EmailNotifier(
                        self._email_settings(),
                        utc_date_provider=lambda: date(2026, 12, 9),
                        store=store,
                    )
                    engine = StrategyEngine(
                        config_path=get_resource_path("config/markets.yaml"),
                        email_notifier=notifier,
                        store=store,
                    )
                    engine._build_feed = lambda _tf: EodGapFeed()  # type: ignore[method-assign]
                    asyncio.run(engine.initialize())

                    self.assertEqual(smtp_inst.send_message.call_count, 1)
                    sent_msg = smtp_inst.send_message.call_args[0][0]
                    self.assertIn("[GABTRADE][UPDATE - NOC][A-INTRADAY] GOLD BUY zamknięty: EOD_CLOSE", sent_msg["Subject"])

                    closed = store.load_recent_closed_tracked_signals(limit=10)
                    self.assertEqual(len(closed), 1)
                    self.assertEqual(closed[0].outcome, "EOD_CLOSE")
                    self.assertEqual(closed[0].closed_at, t_2130)
                    self.assertTrue(closed[0].is_time_exit)
                    # close=2655.0 - half_spread(0.1) = 2654.90 -> +4.90 pkt / 10.0 risk = +0.49R
                    self.assertEqual(closed[0].exit_price, 2654.9)
                    self.assertEqual(closed[0].pnl_r, 0.49)

    def test_gap_recovery_never_opens_historical_entries_and_persists_email_quota(self) -> None:
        import asyncio
        from datetime import date, datetime, timezone
        from unittest.mock import MagicMock, patch

        # Luka zawiera idealną świecę pullbackową z sesji — nie wolno otworzyć historycznej pozycji ani wysłać maila wejścia!
        t_base = int(datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc).timestamp())
        warmup_m15 = self._build_uptrend_m15(t_base, count=260)
        ema20_val = ema_series([c.close for c in warmup_m15], 20)[-1]
        historical_pullback = Candle(
            time=t_base + 900,  # 12:15 UTC (w sesji!)
            open=round(ema20_val + 0.1, 2),
            high=round(ema20_val + 0.5, 2),
            low=round(ema20_val - 0.1, 2),
            close=round(ema20_val + 0.4, 2),
            volume=200.0,
            spread=0.1,
            is_closed=True,
        )
        later_bars = [
            Candle(
                time=t_base + i * 900,
                open=historical_pullback.close,
                high=historical_pullback.close + 0.3,
                low=historical_pullback.close - 0.2,
                close=historical_pullback.close + 0.1,
                volume=200.0,
                spread=0.1,
                is_closed=True,
            )
            for i in range(2, 12)
        ]
        full_seq = warmup_m15 + [historical_pullback] + later_bars
        h1_candles = self._build_uptrend_h1(later_bars[-1].time + 3600, count=270)

        class SleepRecoveryFeed:
            mode = "binance"
            timeframe = "M15"
            poll_interval_sec = 3.0

            def __init__(self) -> None:
                self.use_after_sleep = False

            async def fetch_initial_history(self, symbol: str, count: int = 150, timeframe: str | None = None) -> list[Candle]:
                if timeframe == "H1":
                    return list(h1_candles)
                return list(warmup_m15 if not self.use_after_sleep else full_seq[-count:])

            async def fetch_latest(self, symbol: str, timeframe: str | None = None) -> list[Candle]:
                if timeframe == "H1":
                    return [h1_candles[-1]]
                return [warmup_m15[-1]] if not self.use_after_sleep else later_bars[-3:]

            async def fetch_history_range(self, symbol: str, start_sec: int, end_sec: int, timeframe: str | None = None) -> list[Candle]:
                src = h1_candles if timeframe == "H1" else full_seq
                return [c for c in src if start_sec <= c.time <= end_sec]

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "quota.db"
            fixed_day = date(2026, 12, 8)
            with patch("engine.email_notifier.smtplib.SMTP_SSL") as mock_ssl:
                smtp_inst = MagicMock()
                mock_ssl.return_value.__enter__.return_value = smtp_inst

                # 1. Start przed uśpieniem + symulacja wybudzenia (luka w fetch_latest > 45 min)
                with CandleStore(db_path=db_path) as store1:
                    notifier1 = EmailNotifier(
                        self._email_settings(max_per_day=2),
                        utc_date_provider=lambda: fixed_day,
                        store=store1,
                    )
                    feed = SleepRecoveryFeed()
                    engine1 = StrategyEngine(
                        config_path=get_resource_path("config/markets.yaml"),
                        email_notifier=notifier1,
                        store=store1,
                    )
                    engine1._build_feed = lambda _tf: feed  # type: ignore[method-assign]
                    asyncio.run(engine1.initialize())

                    # Po wybudzeniu pojawia się luka czasowa zawierająca historical_pullback
                    feed.use_after_sleep = True
                    _, changed_gap = asyncio.run(engine1.step_all())
                    self.assertEqual(changed_gap, [])
                    self.assertEqual(store1.load_open_tracked_signals(), [])
                    self.assertEqual(engine1.get_signal_log(limit=50), [])
                    self.assertEqual(smtp_inst.send_message.call_count, 0)

                    # 2. Sprawdzenie trwałego limitu sent_today w email_alert_log po restarcie
                    gold = engine1._profiles["GOLD"].signal_profiles()[0]
                    sig1 = SignalLogEntry(
                        id="GOLD-A-INTRADAY-1000-BUY",
                        time=1000,
                        symbol="GOLD",
                        strategy="PullbackStrategy",
                        signal="BUY",
                        entry=2650.0,
                        stop_loss=2640.0,
                        take_profit=2670.0,
                        risk_reward=2.0,
                        confidence=0.8,
                        reason="test1",
                        profile_id="A-INTRADAY",
                    )
                    sig2 = SignalLogEntry(
                        id="GOLD-A-INTRADAY-2000-BUY",
                        time=2000,
                        symbol="GOLD",
                        strategy="PullbackStrategy",
                        signal="BUY",
                        entry=2650.0,
                        stop_loss=2640.0,
                        take_profit=2670.0,
                        risk_reward=2.0,
                        confidence=0.8,
                        reason="test2",
                        profile_id="A-INTRADAY",
                    )
                    sig3 = SignalLogEntry(
                        id="GOLD-A-INTRADAY-3000-BUY",
                        time=3000,
                        symbol="GOLD",
                        strategy="PullbackStrategy",
                        signal="BUY",
                        entry=2650.0,
                        stop_loss=2640.0,
                        take_profit=2670.0,
                        risk_reward=2.0,
                        confidence=0.8,
                        reason="test3",
                        profile_id="A-INTRADAY",
                    )
                    self.assertTrue(asyncio.run(notifier1.notify_signal(sig1, gold, "UP", "M15")))
                    self.assertEqual(notifier1.get_status()["sent_today"], 1)

                # Restart notifiers na tej samej bazie SQLite: pamięta sent_today=1 i blokuje po 2/2
                with CandleStore(db_path=db_path) as store2:
                    notifier2 = EmailNotifier(
                        self._email_settings(max_per_day=2),
                        utc_date_provider=lambda: fixed_day,
                        store=store2,
                    )
                    self.assertEqual(notifier2.get_status()["sent_today"], 1)
                    # Duplikat sig1 po restarcie jest zablokowany przez email_alert_log
                    self.assertFalse(asyncio.run(notifier2.notify_signal(sig1, gold, "UP", "M15")))
                    # sig2 mieści się (2/2), sig3 jest zablokowany przez limit dzienny
                    self.assertTrue(asyncio.run(notifier2.notify_signal(sig2, gold, "UP", "M15")))
                    self.assertFalse(asyncio.run(notifier2.notify_signal(sig3, gold, "UP", "M15")))
                    self.assertEqual(notifier2.get_status()["sent_today"], 2)


class ChartTimeframeAndResilienceV034Tests(unittest.TestCase):
    @staticmethod
    def _build_bars(tf_sec: int, end_ts: int, count: int, base_price: float = 2600.0) -> list[Candle]:
        bars: list[Candle] = []
        price = base_price
        start_ts = end_ts - ((count - 1) * tf_sec)
        for i in range(count):
            open_p = price
            close_p = price + (0.4 if i % 3 != 2 else -0.2)
            bars.append(
                Candle(
                    time=start_ts + i * tf_sec,
                    open=round(open_p, 2),
                    high=round(max(open_p, close_p) + 0.3, 2),
                    low=round(min(open_p, close_p) - 0.3, 2),
                    close=round(close_p, 2),
                    volume=150.0,
                    spread=0.1,
                    is_closed=True,
                )
            )
            price = close_p
        return bars

    def test_chart_snapshot_m5_h1_uses_sqlite_cache_fetches_delta_and_keeps_m15_engine_intact(self) -> None:
        import asyncio
        import time as pytime

        now_sec = int(pytime.time())
        m15_latest_closed = ((now_sec // 900) * 900) - 900
        m5_latest_closed = ((now_sec // 300) * 300) - 300
        h1_latest_closed = ((now_sec // 3600) * 3600) - 3600

        m15_bars = self._build_bars(900, m15_latest_closed, 260)
        m5_bars = self._build_bars(300, m5_latest_closed, 300, base_price=2610.0)
        h1_bars = self._build_bars(3600, h1_latest_closed, 300, base_price=2400.0)

        class MultiTfFeed:
            timeframe = "M15"
            poll_interval_sec = 3.0

            def __init__(self) -> None:
                self.initial_calls: list[tuple[str, str, int]] = []
                self.range_calls: list[tuple[str, str, int, int]] = []

            async def fetch_initial_history(
                self, symbol: str, count: int = 150, timeframe: str | None = None
            ) -> list[Candle]:
                tf = timeframe or "M15"
                self.initial_calls.append((symbol, tf, count))
                if tf == "M5":
                    return list(m5_bars[-count:])
                if tf == "H1":
                    return list(h1_bars[-count:])
                return list(m15_bars[-count:])

            async def fetch_latest(
                self, symbol: str, timeframe: str | None = None
            ) -> list[Candle]:
                tf = timeframe or "M15"
                if tf == "H1":
                    return [h1_bars[-1]]
                return [m15_bars[-1]]

            async def fetch_history_range(
                self,
                symbol: str,
                start_sec: int,
                end_sec: int,
                timeframe: str | None = None,
            ) -> list[Candle]:
                tf = timeframe or "M15"
                self.range_calls.append((symbol, tf, start_sec, end_sec))
                src = m5_bars if tf == "M5" else (h1_bars if tf == "H1" else m15_bars)
                return [c for c in src if start_sec <= c.time <= end_sec]

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "chart_tf.db"
            with CandleStore(db_path=db_path) as store:
                # Wstępnie zapisujemy starszy cache M5 (brakuje 3 ostatnich świec)
                store.upsert_candles("GOLD", "M5", m5_bars[:-3])

                feed = MultiTfFeed()
                engine = StrategyEngine(
                    config_path=get_resource_path("config/markets.yaml"),
                    store=store,
                    startup_retry_delays=(),
                )
                engine._build_feed = lambda _tf: feed  # type: ignore[method-assign]
                asyncio.run(engine.initialize())

                calls_after_init = len(feed.initial_calls) + len(feed.range_calls)
                m15_buf_before = list(engine._candles["GOLD"])

                # 1. Natywny M15 -> 0 wywołań sieciowych
                snap_m15 = asyncio.run(engine.get_chart_snapshot("GOLD", timeframe="M15"))
                self.assertEqual(snap_m15["timeframe"], "M15")
                self.assertEqual(snap_m15["strategy_timeframe"], "M15")
                self.assertNotIn("feed", snap_m15)
                self.assertEqual(
                    len(feed.initial_calls) + len(feed.range_calls),
                    calls_after_init,
                )

                # 2. Przełączenie na M5 -> dociąga wyłącznie brakującą deltę (3 świece) dla GOLD
                snap_m5_first = asyncio.run(engine.get_chart_snapshot("GOLD", timeframe="M5"))
                self.assertEqual(snap_m5_first["timeframe"], "M5")
                self.assertEqual(snap_m5_first["strategy_timeframe"], "M15")
                self.assertEqual(len(snap_m5_first["candles"]), 300)
                self.assertEqual(snap_m5_first["candles"][-1]["time"], m5_bars[-1].time)
                self.assertEqual(len(snap_m5_first["indicators"]["ema_fast"]), 300)
                self.assertEqual(len(snap_m5_first["indicators"]["ema_slow"]), 300)
                self.assertEqual(snap_m5_first["htf_bias"], engine.get_overview()["GOLD"]["htf_bias"])
                self.assertEqual(
                    [(sym, tf) for sym, tf, _, _ in feed.range_calls if tf == "M5"],
                    [("GOLD", "M5")],
                )

                # 3. Drugie przełączenie na M5 -> natychmiast z SQLite (0 nowych wywołań sieciowych!)
                range_count_before = len(feed.range_calls)
                init_count_before = len(feed.initial_calls)
                snap_m5_cached = asyncio.run(engine.get_chart_snapshot("GOLD", timeframe="M5"))
                self.assertEqual(len(snap_m5_cached["candles"]), 300)
                self.assertEqual(len(feed.range_calls), range_count_before)
                self.assertEqual(len(feed.initial_calls), init_count_before)

                # 4. Przełączenie na H1 -> korzysta z SQLite, nie modyfikuje bufora M15 silnika
                snap_h1 = asyncio.run(engine.get_chart_snapshot("GOLD", timeframe="H1"))
                self.assertEqual(snap_h1["timeframe"], "H1")
                self.assertEqual(snap_h1["strategy_timeframe"], "M15")
                self.assertGreaterEqual(len(snap_h1["candles"]), 250)
                self.assertEqual(list(engine._candles["GOLD"]), m15_buf_before)

    def test_resilient_startup_retries_and_recovers_using_sqlite_buffer(self) -> None:
        import asyncio
        import time as pytime

        now_sec = int(pytime.time())
        m15_latest_closed = ((now_sec // 900) * 900) - 900
        h1_latest_closed = ((now_sec // 3600) * 3600) - 3600

        m15_bars = self._build_bars(900, m15_latest_closed, 260)
        h1_bars = self._build_bars(3600, h1_latest_closed, 260, base_price=2400.0)

        class FlakyFeed:
            timeframe = "M15"
            poll_interval_sec = 3.0

            def __init__(self) -> None:
                self.online = False
                self.initial_attempts = 0

            async def fetch_initial_history(
                self, symbol: str, count: int = 150, timeframe: str | None = None
            ) -> list[Candle]:
                self.initial_attempts += 1
                if not self.online:
                    raise ConnectionError("Binance chwilowo niedostępny")
                tf = timeframe or "M15"
                return list(h1_bars[-count:] if tf == "H1" else m15_bars[-count:])

            async def fetch_latest(
                self, symbol: str, timeframe: str | None = None
            ) -> list[Candle]:
                if not self.online:
                    return []
                tf = timeframe or "M15"
                return [h1_bars[-1]] if tf == "H1" else [m15_bars[-1]]

            async def fetch_history_range(
                self,
                symbol: str,
                start_sec: int,
                end_sec: int,
                timeframe: str | None = None,
            ) -> list[Candle]:
                if not self.online:
                    return []
                tf = timeframe or "M15"
                src = h1_bars if tf == "H1" else m15_bars
                return [c for c in src if start_sec <= c.time <= end_sec]

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "resilient.db"
            with CandleStore(db_path=db_path) as store:
                # Zapisujemy bufor SQLite dla GOLD (brak 2 ostatnich świec M15)
                store.upsert_candles("GOLD", "M15", m15_bars[:-2])
                store.upsert_candles("GOLD", "H1", h1_bars)

                feed = FlakyFeed()
                engine = StrategyEngine(
                    config_path=get_resource_path("config/markets.yaml"),
                    store=store,
                    startup_retry_delays=(0.01, 0.01),
                )
                engine._build_feed = lambda _tf: feed  # type: ignore[method-assign]

                # Start mimo awarii sieci -> nie spada do replay, używa bufora SQLite
                asyncio.run(engine.initialize())
                self.assertEqual(engine.mode, "live")
                self.assertEqual(len(engine._candles["GOLD"]), 258)
                self.assertGreater(feed.initial_attempts, 1)
                self.assertIn("GOLD", engine._pending_initial_sync)
                self.assertIn("US500", engine._pending_initial_sync)

                # Sieć wraca -> step_all() dociąga lukę dla GOLD oraz pełną historię dla US500/US100
                feed.online = True
                updates, _ = asyncio.run(engine.step_all())
                self.assertEqual(len(updates), 3)
                self.assertEqual(engine._candles["GOLD"][-1].time, m15_bars[-1].time)
                self.assertGreaterEqual(len(engine._candles["US500"]), 250)
                self.assertEqual(engine._pending_initial_sync, set())


if __name__ == "__main__":
    unittest.main()
