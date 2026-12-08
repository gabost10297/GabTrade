from datetime import datetime

from engine.markets import resolve_timezone
from engine.models import SignalLogEntry, TimeframeType

from .runner import SymbolBacktestResult, compute_metrics


def format_timestamp(unix_sec: int) -> str:
    if unix_sec <= 0:
        return "—"
    tz = resolve_timezone("Europe/Warsaw")
    return datetime.fromtimestamp(unix_sec, tz=tz).strftime("%Y-%m-%d %H:%M")


def _format_profit_factor(pf: float) -> str:
    if pf == float("inf"):
        return "inf"
    return f"{pf:.2f}"


def _format_summary_row(
    label: str,
    candles_count: int,
    spread_label: str,
    metrics: dict[str, float | int],
) -> str:
    wl = f"{metrics['wins']}/{metrics['losses']}"
    return (
        f"{label:<8} {candles_count:>7} {spread_label:>7} "
        f"{metrics['total']:>7} {wl:>9} {metrics['win_rate']:>6.1f}% "
        f"{metrics['total_r']:>+8.2f}R {metrics['expectancy_r']:>+7.2f}R "
        f"{_format_profit_factor(float(metrics['profit_factor'])):>6} "
        f"{metrics['max_dd_r']:>7.2f}R {metrics['max_loss_streak']:>11}"
    )


def print_report(
    results: list[SymbolBacktestResult],
    timeframe: TimeframeType,
    days: int,
    strategy_name: str,
    show_trades: int,
) -> None:
    print()
    print(f"=== GabTrade Backtest | {strategy_name} | {timeframe} | okno {days} dni ===")
    print()
    header = (
        f"{'RYNEK':<8} {'ŚWIECE':>7} {'SPREAD':>7} {'TRANZ.':>7} {'W/L':>9} "
        f"{'WR%':>7} {'SUMA R':>9} {'EXP R':>8} {'PF':>6} {'MAX DD':>8} {'MAX SERIA L':>11}"
    )
    print(header)
    print("-" * len(header))

    all_closed: list[SignalLogEntry] = []

    for res in results:
        all_closed.extend(res.closed_signals)
        metrics = compute_metrics(res.closed_signals)
        print(
            _format_summary_row(
                res.symbol,
                res.candles_count,
                f"{res.assumed_spread:.2f}",
                metrics,
            )
        )

    print("-" * len(header))
    total_metrics = compute_metrics(all_closed)
    total_candles = sum(r.candles_count for r in results)
    print(_format_summary_row("RAZEM", total_candles, "—", total_metrics))

    print("\nZakres danych i rozkład reżimów (liczba świec):")
    for res in results:
        date_span = f"{format_timestamp(res.start_time)} -> {format_timestamp(res.end_time)}"
        open_tag = (
            f" | 1 pozycja OPEN ({res.open_signal.signal})" if res.open_signal else ""
        )
        regimes = ", ".join(f"{k}: {v}" for k, v in res.regime_counts.most_common())
        print(f"  {res.symbol:<6} [{date_span}]{open_tag}")
        print(f"         {regimes}")

    if show_trades > 0 and all_closed:
        ordered = sorted(all_closed, key=lambda s: s.time, reverse=True)[:show_trades]
        print(f"\nOstatnie {len(ordered)} zamkniętych transakcji:")
        for sig in ordered:
            print(
                f"  {format_timestamp(sig.time)} | {sig.symbol:<5} {sig.signal:<4} | "
                f"E: {sig.entry:.2f} SL: {sig.stop_loss:.2f} TP: {sig.take_profit:.2f} | "
                f"{sig.outcome:<4} ({sig.pnl_r:+.1f}R, {sig.pnl_points:+.2f} pkt)"
            )
