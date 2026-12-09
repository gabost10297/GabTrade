import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from engine.markets import is_in_session
from engine.models import Candle, MarketProfile, SignalLogEntry, TimeframeType
from engine.signal_tracker import build_signal_entry, resolve_signal_on_candle
from strategies import PullbackStrategy, Strategy, create_strategy

from .htf import HTF_MODES, HtfBias, HtfMode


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
) -> SymbolBacktestResult:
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
            if resolve_signal_on_candle(
                open_signal,
                current,
                profile.digits,
                break_even_r=break_even_r,
            ):
                _apply_roundtrip_fee(open_signal, open_risk_points, fee_bps)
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


def _apply_roundtrip_fee(
    signal: SignalLogEntry, risk_points: float, fee_bps: float
) -> None:
    if fee_bps > 0.0 and risk_points > 0.0:
        fee_points = signal.entry * (2.0 * fee_bps / 10_000.0)
        fee_r = fee_points / risk_points
        signal.pnl_r = round((signal.pnl_r or 0.0) - fee_r, 4)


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
) -> SweepResult:
    """Przeprowadza sweep parametrów (RR x SL_ATR x HTF) spójny z run_symbol_backtest."""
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
                    if resolve_signal_on_candle(
                        open_signal,
                        current,
                        profile.digits,
                        break_even_r=break_even_r,
                    ):
                        _apply_roundtrip_fee(open_signal, open_risk_points, fee_bps)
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
