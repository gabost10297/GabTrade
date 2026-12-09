import math
import statistics
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from engine.markets import is_in_session
from engine.models import Candle, MarketProfile, SignalLogEntry, TimeframeType
from engine.signal_tracker import build_signal_entry, resolve_signal_on_candle
from strategies import PullbackStrategy, Strategy, create_strategy

from .htf import HTF_MODES, HtfBias, HtfMode

SECONDS_PER_HOUR = 3600.0
SECONDS_PER_DAY = 86_400
ROLLOVER_HOUR_UTC = 22


@dataclass(slots=True)
class SymbolBacktestResult:
    symbol: str
    candles_count: int
    start_time: int
    end_time: int
    assumed_spread: float
    closed_signals: list[SignalLogEntry]
    open_signal: SignalLogEntry | None
    regime_counts: Counter[str]


def count_overnight_rollovers(
    open_time: int,
    close_time: int,
    rollover_hour_utc: int = ROLLOVER_HOUR_UTC,
) -> int:
    """Zlicza przekroczenia godziny rolki swapowej (domyślnie 22:00 UTC) w przedziale (open_time, close_time]."""
    if close_time <= open_time:
        return 0
    offset = rollover_hour_utc * 3600
    return ((close_time - offset) // SECONDS_PER_DAY) - ((open_time - offset) // SECONDS_PER_DAY)


def _populate_close_metadata(signal: SignalLogEntry) -> None:
    closed_at = signal.closed_at if signal.closed_at is not None else signal.resolved_time
    if closed_at is None:
        return
    signal.closed_at = closed_at
    signal.duration_hours = max(0.0, (closed_at - signal.time) / SECONDS_PER_HOUR)
    signal.overnight_nights = count_overnight_rollovers(signal.time, closed_at)


def parse_hhmm_utc(value: str | None) -> tuple[int, int] | None:
    """Parsuje godzinę UTC w formacie HH:MM; zwraca None dla pustej wartości."""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        parsed = datetime.strptime(cleaned, "%H:%M")
    except ValueError as exc:
        raise ValueError(
            f"Nieprawidłowy format godziny UTC ({value}); oczekiwano HH:MM."
        ) from exc
    return parsed.hour, parsed.minute


def _eod_offset_seconds(eod_close_utc: str | None) -> int | None:
    parsed = parse_hhmm_utc(eod_close_utc)
    if parsed is None:
        return None
    hour, minute = parsed
    return (hour * 3600) + (minute * 60)


def _should_close_on_max_hold(
    open_time: int,
    candle_time: int,
    max_hold_hours: float,
) -> bool:
    if max_hold_hours <= 0.0 or candle_time <= open_time:
        return False
    return (candle_time - open_time) >= (max_hold_hours * SECONDS_PER_HOUR) - 1e-9


def _should_close_eod_utc(
    open_time: int,
    candle_time: int,
    eod_offset_sec: int | None,
) -> bool:
    if eod_offset_sec is None or candle_time <= open_time:
        return False
    day_idx = ((open_time - eod_offset_sec) // SECONDS_PER_DAY) + 1
    next_eod_ts = (day_idx * SECONDS_PER_DAY) + eod_offset_sec
    return candle_time >= next_eod_ts


def _close_on_candle_close(
    entry: SignalLogEntry,
    candle: Candle,
    digits: int,
    risk_points: float,
) -> None:
    """Zamyka otwartą pozycję po cenie close świecy z uwzględnieniem spreadu."""
    half_spread = candle.spread / 2.0
    sign = 1.0 if entry.signal == "BUY" else -1.0
    exit_price = round(candle.close - (sign * half_spread), digits)
    pnl_points_raw = (exit_price - entry.entry) * sign
    pnl_r_raw = pnl_points_raw / risk_points if risk_points > 0.0 else 0.0

    if pnl_r_raw > 1e-9:
        entry.outcome = "WIN"
    elif pnl_r_raw < -1e-9:
        entry.outcome = "LOSS"
    else:
        entry.outcome = "BE"

    entry.exit_price = exit_price
    entry.resolved_time = candle.time
    entry.closed_at = candle.time
    entry.is_time_exit = True
    entry.pnl_points = round(pnl_points_raw, digits)
    entry.pnl_r = round(pnl_r_raw, 4)


def _step_open_signal(
    open_signal: SignalLogEntry,
    candle: Candle,
    digits: int,
    risk_points: float,
    *,
    break_even_r: float | None,
    fee_bps: float,
    max_hold_hours: float,
    eod_offset_sec: int | None = None,
    swap_bps_buy: float = 0.0,
    swap_bps_sell: float = 0.0,
) -> bool:
    """Rozlicza pozycję na bieżącej świecy (SL/TP/BE, potem limit czasu / EOD) i nalicza koszty."""
    closed = resolve_signal_on_candle(
        open_signal,
        candle,
        digits,
        break_even_r=break_even_r,
    )
    if not closed and (
        _should_close_on_max_hold(open_signal.time, candle.time, max_hold_hours)
        or _should_close_eod_utc(open_signal.time, candle.time, eod_offset_sec)
    ):
        _close_on_candle_close(open_signal, candle, digits, risk_points)
        closed = True

    if not closed:
        return False

    _populate_close_metadata(open_signal)
    _apply_execution_costs(
        open_signal,
        risk_points,
        fee_bps=fee_bps,
        swap_bps_buy=swap_bps_buy,
        swap_bps_sell=swap_bps_sell,
    )
    return True


def run_symbol_backtest(
    profile: MarketProfile,
    candles: list[Candle],
    strategy_name: str,
    window_size: int = 500,
    min_warmup: int = 250,
    strategy: Strategy | None = None,
    break_even_r: float | None = None,
    fee_bps: float = 0.0,
    htf_biases: Sequence[HtfBias | None] | None = None,
    max_hold_hours: float = 0.0,
    eod_close_utc: str | None = None,
    swap_bps_buy: float = 0.0,
    swap_bps_sell: float = 0.0,
) -> SymbolBacktestResult:
    if max_hold_hours < 0.0:
        raise ValueError(f"max_hold_hours nie może być ujemne (otrzymano {max_hold_hours})")
    eod_offset_sec = _eod_offset_seconds(eod_close_utc)
    if htf_biases is not None and len(htf_biases) != len(candles):
        raise ValueError(
            f"Długość htf_biases ({len(htf_biases)}) musi być równa liczbie świec ({len(candles)})"
        )

    strategy_instance = strategy or create_strategy(strategy_name)
    closed_signals: list[SignalLogEntry] = []
    open_signal: SignalLogEntry | None = None
    open_risk_points = 0.0
    regime_counts: Counter[str] = Counter()

    avg_spread = (
        round(sum(c.spread for c in candles) / len(candles), profile.digits)
        if candles
        else 0.0
    )

    if len(candles) < min_warmup:
        return SymbolBacktestResult(
            symbol=profile.symbol,
            candles_count=len(candles),
            start_time=candles[0].time if candles else 0,
            end_time=candles[-1].time if candles else 0,
            assumed_spread=avg_spread,
            closed_signals=[],
            open_signal=None,
            regime_counts=regime_counts,
        )

    for idx in range(min_warmup, len(candles) + 1):
        current = candles[idx - 1]

        if open_signal is not None:
            if _step_open_signal(
                open_signal,
                current,
                profile.digits,
                open_risk_points,
                break_even_r=break_even_r,
                fee_bps=fee_bps,
                max_hold_hours=max_hold_hours,
                eod_offset_sec=eod_offset_sec,
                swap_bps_buy=swap_bps_buy,
                swap_bps_sell=swap_bps_sell,
            ):
                closed_signals.append(open_signal)
                open_signal = None
                open_risk_points = 0.0

        window = candles[max(0, idx - window_size) : idx]
        in_sess = is_in_session(profile, current.time)
        if htf_biases is not None:
            ev = strategy_instance.evaluate(
                window,
                profile,
                is_closed=True,
                in_session=in_sess,
                has_open_position=open_signal is not None,
                htf_bias=htf_biases[idx - 1],
            )
        else:
            ev = strategy_instance.evaluate(
                window,
                profile,
                is_closed=True,
                in_session=in_sess,
                has_open_position=open_signal is not None,
            )
        regime_counts[ev.regime] += 1

        if open_signal is None:
            entry = build_signal_entry(ev)
            if entry is not None:
                open_signal = entry
                open_risk_points = max(
                    abs(entry.entry - entry.stop_loss),
                    10 ** (-profile.digits),
                )

    return SymbolBacktestResult(
        symbol=profile.symbol,
        candles_count=len(candles),
        start_time=candles[0].time,
        end_time=candles[-1].time,
        assumed_spread=avg_spread,
        closed_signals=closed_signals,
        open_signal=open_signal,
        regime_counts=regime_counts,
    )


def compute_metrics(signals: list[SignalLogEntry]) -> dict[str, float | int]:
    total = len(signals)
    wins = sum(1 for s in signals if s.outcome == "WIN")
    losses = sum(1 for s in signals if s.outcome == "LOSS")
    be_count = sum(1 for s in signals if s.outcome == "BE")
    total_r = sum(s.pnl_r or 0.0 for s in signals)
    gross_win_r = sum(s.pnl_r or 0.0 for s in signals if (s.pnl_r or 0.0) > 0)
    gross_loss_r = abs(sum(s.pnl_r or 0.0 for s in signals if (s.pnl_r or 0.0) < 0))

    win_rate = (wins / total * 100.0) if total > 0 else 0.0
    expectancy_r = (total_r / total) if total > 0 else 0.0
    if gross_loss_r > 0:
        profit_factor = gross_win_r / gross_loss_r
    elif gross_win_r > 0:
        profit_factor = float("inf")
    else:
        profit_factor = 0.0

    equity = 0.0
    peak = 0.0
    max_dd_r = 0.0
    curr_loss_streak = 0
    max_loss_streak = 0

    for sig in sorted(signals, key=lambda item: item.resolved_time or item.time):
        pnl = sig.pnl_r or 0.0
        equity += pnl
        if equity > peak:
            peak = equity
        dd = peak - equity
        if dd > max_dd_r:
            max_dd_r = dd

        if sig.outcome == "LOSS":
            curr_loss_streak += 1
            if curr_loss_streak > max_loss_streak:
                max_loss_streak = curr_loss_streak
        else:
            curr_loss_streak = 0

    return {
        "total": total,
        "wins": wins,
        "losses": losses,
        "be": be_count,
        "win_rate": win_rate,
        "total_r": total_r,
        "expectancy_r": expectancy_r,
        "profit_factor": profit_factor,
        "max_dd_r": max_dd_r,
        "max_loss_streak": max_loss_streak,
    }


@dataclass(slots=True)
class DurationStats:
    count: int
    median_hours: float | None
    mean_hours: float | None
    max_hours: float | None


@dataclass(slots=True)
class SegmentStats:
    count: int
    wins: int
    win_rate: float
    total_r: float
    nights: int = 0


@dataclass(slots=True)
class TradeBreakdownStats:
    total: int
    win_duration: DurationStats
    loss_duration: DurationStats
    intraday: SegmentStats
    overnight: SegmentStats
    buy: SegmentStats
    sell: SegmentStats


def _compute_duration_stats(
    signals: Sequence[SignalLogEntry],
    outcome: str,
) -> DurationStats:
    durations = [
        s.duration_hours
        for s in signals
        if s.outcome == outcome and s.duration_hours is not None
    ]
    if not durations:
        return DurationStats(count=0, median_hours=None, mean_hours=None, max_hours=None)
    return DurationStats(
        count=len(durations),
        median_hours=float(statistics.median(durations)),
        mean_hours=sum(durations) / len(durations),
        max_hours=max(durations),
    )


def _compute_segment_stats(signals: Sequence[SignalLogEntry]) -> SegmentStats:
    count = len(signals)
    wins = sum(1 for s in signals if s.outcome == "WIN")
    win_rate = (wins / count * 100.0) if count > 0 else 0.0
    total_r = sum(s.pnl_r or 0.0 for s in signals)
    nights = sum(s.overnight_nights for s in signals)
    return SegmentStats(
        count=count,
        wins=wins,
        win_rate=win_rate,
        total_r=total_r,
        nights=nights,
    )


def compute_trade_breakdown_stats(
    signals: Sequence[SignalLogEntry],
) -> TradeBreakdownStats:
    """Wylicza statystyki czasu trwania (WIN/LOSS), Intraday vs Overnight, nocy swapowych oraz BUY vs SELL."""
    return TradeBreakdownStats(
        total=len(signals),
        win_duration=_compute_duration_stats(signals, "WIN"),
        loss_duration=_compute_duration_stats(signals, "LOSS"),
        intraday=_compute_segment_stats([s for s in signals if s.overnight_nights == 0]),
        overnight=_compute_segment_stats([s for s in signals if s.overnight_nights >= 1]),
        buy=_compute_segment_stats([s for s in signals if s.signal == "BUY"]),
        sell=_compute_segment_stats([s for s in signals if s.signal == "SELL"]),
    )


def split_half_window_r(
    signals: Sequence[SignalLogEntry],
    start_time: int,
    end_time: int,
) -> tuple[float, float]:
    """Dzieli sumę R zamkniętych transakcji na dwie równe połowy czasowe [start_time, end_time]."""
    if not signals or end_time <= start_time:
        return 0.0, 0.0
    mid_time = start_time + ((end_time - start_time) / 2.0)
    p1_r = sum((sig.pnl_r or 0.0) for sig in signals if sig.time < mid_time)
    p2_r = sum((sig.pnl_r or 0.0) for sig in signals if sig.time >= mid_time)
    return p1_r, p2_r


@dataclass(slots=True)
class SweepRowResult:
    rr: float
    sl_atr_mult: float
    htf_mode: HtfMode
    is_baseline: bool
    metrics: dict[str, float | int]
    p1_r: float
    p2_r: float


@dataclass(slots=True)
class SweepResult:
    symbol: str
    timeframe: TimeframeType
    days: int
    candles_count: int
    base_rr: float
    base_sl_atr_mult: float
    sl_grid: tuple[float, ...]
    rows_sorted: list[SweepRowResult]
    baseline_row: SweepRowResult
    baseline_rank: int | None


SWEEP_RR_VALUES: tuple[float, ...] = (2.0, 2.5, 3.0)
SWEEP_SL_SCALES: tuple[float, ...] = (1.0, 1.5, 2.0)


def _apply_execution_costs(
    signal: SignalLogEntry,
    risk_points: float,
    *,
    fee_bps: float = 0.0,
    swap_bps_buy: float = 0.0,
    swap_bps_sell: float = 0.0,
) -> None:
    if risk_points <= 0.0:
        return
    total_cost_bps = 0.0
    if fee_bps > 0.0:
        total_cost_bps += 2.0 * fee_bps
    swap_bps = swap_bps_buy if signal.signal == "BUY" else swap_bps_sell
    if signal.overnight_nights > 0 and swap_bps != 0.0:
        total_cost_bps += signal.overnight_nights * swap_bps
    if total_cost_bps != 0.0:
        cost_points = signal.entry * (total_cost_bps / 10_000.0)
        cost_r = cost_points / risk_points
        signal.pnl_r = round((signal.pnl_r or 0.0) - cost_r, 4)


def run_parameter_sweep(
    profile: MarketProfile,
    candles: list[Candle],
    timeframe: TimeframeType,
    days: int,
    htf_bias_table: dict[HtfMode, list[HtfBias | None]],
    *,
    rr_values: Sequence[float] = SWEEP_RR_VALUES,
    sl_atr_multipliers: Sequence[float] | None = None,
    htf_modes: Sequence[HtfMode] = HTF_MODES,
    strategy_name: str = PullbackStrategy.name,
    window_size: int = 500,
    min_warmup: int = 250,
    break_even_r: float | None = None,
    fee_bps: float = 0.0,
    max_hold_hours: float = 0.0,
    eod_close_utc: str | None = None,
    swap_bps_buy: float = 0.0,
    swap_bps_sell: float = 0.0,
) -> SweepResult:
    """Przeprowadza sweep parametrów (RR x SL_ATR x HTF) spójny z run_symbol_backtest."""
    if max_hold_hours < 0.0:
        raise ValueError(f"max_hold_hours nie może być ujemne (otrzymano {max_hold_hours})")
    eod_offset_sec = _eod_offset_seconds(eod_close_utc)
    base_rr = profile.risk_reward
    base_sl = profile.sl_atr_mult
    sl_grid = (
        tuple(float(v) for v in sl_atr_multipliers)
        if sl_atr_multipliers is not None
        else tuple(round(base_sl * scale, 4) for scale in SWEEP_SL_SCALES)
    )

    for mode in htf_modes:
        if mode not in htf_bias_table:
            raise ValueError(f"Brak mapowania biasu HTF dla trybu: {mode}")
        if len(htf_bias_table[mode]) != len(candles):
            raise ValueError(
                f"Długość htf_bias_table[{mode}] ({len(htf_bias_table[mode])}) "
                f"różna od liczby świec ({len(candles)})"
            )

    start_time = candles[0].time if candles else 0
    end_time = candles[-1].time if candles else 0

    # Wstępne wyznaczenie indeksów potencjalnych sygnałów (niezależnych od SL/RR/HTF/pozycji)
    base_strategy = create_strategy(strategy_name)
    candidate_indices: set[int] = set()
    if len(candles) >= min_warmup:
        for idx in range(min_warmup, len(candles) + 1):
            current = candles[idx - 1]
            if not is_in_session(profile, current.time):
                continue
            if current.spread > profile.max_spread:
                continue
            window = candles[max(0, idx - window_size) : idx]
            ev = base_strategy.evaluate(
                window,
                profile,
                is_closed=True,
                in_session=True,
                has_open_position=False,
            )
            if ev.signal in ("BUY", "SELL"):
                candidate_indices.add(idx)

    def _simulate_combo(
        rr: float,
        sl_mult: float,
        htf_mode: HtfMode,
        *,
        is_baseline: bool,
    ) -> SweepRowResult:
        combo_strategy = create_strategy(
            strategy_name,
            rr_override=rr,
            sl_atr_mult=sl_mult,
        )
        biases = htf_bias_table[htf_mode]
        closed_signals: list[SignalLogEntry] = []
        open_signal: SignalLogEntry | None = None
        open_risk_points = 0.0

        if len(candles) >= min_warmup:
            for idx in range(min_warmup, len(candles) + 1):
                current = candles[idx - 1]

                if open_signal is not None:
                    if _step_open_signal(
                        open_signal,
                        current,
                        profile.digits,
                        open_risk_points,
                        break_even_r=break_even_r,
                        fee_bps=fee_bps,
                        max_hold_hours=max_hold_hours,
                        eod_offset_sec=eod_offset_sec,
                        swap_bps_buy=swap_bps_buy,
                        swap_bps_sell=swap_bps_sell,
                    ):
                        closed_signals.append(open_signal)
                        open_signal = None
                        open_risk_points = 0.0

                if open_signal is None and idx in candidate_indices:
                    window = candles[max(0, idx - window_size) : idx]
                    ev = combo_strategy.evaluate(
                        window,
                        profile,
                        is_closed=True,
                        in_session=True,
                        has_open_position=False,
                        htf_bias=biases[idx - 1],
                    )
                    entry = build_signal_entry(ev)
                    if entry is not None:
                        open_signal = entry
                        open_risk_points = max(
                            abs(entry.entry - entry.stop_loss),
                            10 ** (-profile.digits),
                        )

        metrics = compute_metrics(closed_signals)
        p1_r, p2_r = split_half_window_r(closed_signals, start_time, end_time)
        return SweepRowResult(
            rr=rr,
            sl_atr_mult=sl_mult,
            htf_mode=htf_mode,
            is_baseline=is_baseline,
            metrics=metrics,
            p1_r=p1_r,
            p2_r=p2_r,
        )

    rows: list[SweepRowResult] = []
    baseline_row: SweepRowResult | None = None

    for rr in rr_values:
        for sl_mult in sl_grid:
            for htf_mode in htf_modes:
                is_base = (
                    math.isclose(rr, base_rr, rel_tol=0.0, abs_tol=1e-9)
                    and math.isclose(sl_mult, base_sl, rel_tol=0.0, abs_tol=1e-9)
                    and htf_mode == "off"
                )
                row = _simulate_combo(rr, sl_mult, htf_mode, is_baseline=is_base)
                rows.append(row)
                if is_base:
                    baseline_row = row

    rows.sort(
        key=lambda item: (
            float(item.metrics["total_r"]),
            float(item.metrics["profit_factor"]),
            -float(item.metrics["max_dd_r"]),
        ),
        reverse=True,
    )

    baseline_rank: int | None = None
    if baseline_row is not None:
        for pos, item in enumerate(rows, start=1):
            if item.is_baseline:
                baseline_rank = pos
                break
    else:
        baseline_htf = htf_bias_table.get("off") or [None] * len(candles)
        if "off" not in htf_bias_table:
            htf_bias_table["off"] = baseline_htf
        baseline_row = _simulate_combo(base_rr, base_sl, "off", is_baseline=True)

    return SweepResult(
        symbol=profile.symbol,
        timeframe=timeframe,
        days=days,
        candles_count=len(candles),
        base_rr=base_rr,
        base_sl_atr_mult=base_sl,
        sl_grid=sl_grid,
        rows_sorted=rows,
        baseline_row=baseline_row,
        baseline_rank=baseline_rank,
    )
