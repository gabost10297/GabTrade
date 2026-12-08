from collections import Counter
from dataclasses import dataclass

from engine.markets import is_in_session
from engine.models import Candle, MarketProfile, SignalLogEntry
from engine.signal_tracker import build_signal_entry, resolve_signal_on_candle
from strategies import create_strategy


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
    min_warmup: int = 50,
) -> SymbolBacktestResult:
    strategy = create_strategy(strategy_name)
    closed_signals: list[SignalLogEntry] = []
    open_signal: SignalLogEntry | None = None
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
            if resolve_signal_on_candle(open_signal, current, profile.digits):
                closed_signals.append(open_signal)
                open_signal = None

        window = candles[max(0, idx - window_size) : idx]
        ev = strategy.evaluate(
            window,
            profile,
            is_closed=True,
            in_session=is_in_session(profile, current.time),
            has_open_position=open_signal is not None,
        )
        regime_counts[ev.regime] += 1

        if open_signal is None:
            entry = build_signal_entry(ev)
            if entry is not None:
                open_signal = entry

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
        "win_rate": win_rate,
        "total_r": total_r,
        "expectancy_r": expectancy_r,
        "profit_factor": profit_factor,
        "max_dd_r": max_dd_r,
        "max_loss_streak": max_loss_streak,
    }
