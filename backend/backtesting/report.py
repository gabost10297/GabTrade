from datetime import datetime

from engine.markets import resolve_timezone
from engine.models import SignalLogEntry, TimeframeType

from .runner import (
    SweepResult,
    SweepRowResult,
    SymbolBacktestResult,
    compute_metrics,
)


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
    wbel = f"{metrics['wins']}/{metrics['be']}/{metrics['losses']}"
    return (
        f"{label:<8} {candles_count:>7} {spread_label:>7} "
        f"{metrics['total']:>7} {wbel:>11} {metrics['win_rate']:>6.1f}% "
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
        f"{'RYNEK':<8} {'ŚWIECE':>7} {'SPREAD':>7} {'TRANZ.':>7} {'W/BE/L':>11} "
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
                f"{sig.outcome:<4} ({sig.pnl_r:+.2f}R, {sig.pnl_points:+.2f} pkt)"
            )


def _format_symbol_r_pf(metrics: dict[str, float | int]) -> str:
    return f"{metrics['total_r']:+.2f}R/{_format_profit_factor(float(metrics['profit_factor']))}"


def print_ablation_report(
    variant_results: list[tuple[str, list[SymbolBacktestResult]]],
    symbols: list[str],
    timeframe: TimeframeType,
    days: int,
    strategy_name: str,
) -> None:
    """Wypisuje zwartą tabelę porównawczą wyników ablacji filtrów."""
    print()
    print(f"=== GabTrade Ablacja | {strategy_name} | {timeframe} | okno {days} dni ===")
    print()

    sym_headers = " ".join(f"{sym + ' R/PF':>15}" for sym in symbols)
    header = (
        f"{'WARIANT':<13} {sym_headers} "
        f"{'RAZEM TRANZ.':>12} {'RAZEM R':>9} {'PF':>6} {'MAX DD':>8}"
    )
    print(header)
    print("-" * len(header))

    for variant_name, results in variant_results:
        by_sym = {res.symbol: res for res in results}
        all_closed: list[SignalLogEntry] = []
        sym_cells: list[str] = []
        for sym in symbols:
            res = by_sym.get(sym)
            closed = res.closed_signals if res else []
            all_closed.extend(closed)
            sym_cells.append(f"{_format_symbol_r_pf(compute_metrics(closed)):>15}")

        totals = compute_metrics(all_closed)
        sym_part = " ".join(sym_cells)
        print(
            f"{variant_name:<13} {sym_part} "
            f"{totals['total']:>12} {totals['total_r']:>+8.2f}R "
            f"{_format_profit_factor(float(totals['profit_factor'])):>6} "
            f"{totals['max_dd_r']:>7.2f}R"
        )


def _format_sweep_row(row: SweepRowResult, suffix: str = "") -> str:
    m = row.metrics
    p1_p2 = f"{row.p1_r:+.2f}/{row.p2_r:+.2f}"
    line = (
        f"{row.rr:>5.2f} {row.sl_atr_mult:>7.2f} {row.htf_mode:<12} "
        f"{m['total']:>7} {m['win_rate']:>6.1f}% "
        f"{m['total_r']:>+8.2f}R {m['expectancy_r']:>+7.2f}R "
        f"{_format_profit_factor(float(m['profit_factor'])):>6} "
        f"{m['max_dd_r']:>7.2f}R {p1_p2:>16}"
    )
    return f"{line}{suffix}"


def print_sweep_report(sweep: SweepResult, top_n: int = 12) -> None:
    """Wypisuje posortowaną po SUMA R tabelę TOP N + wiersz bazowy do porównania."""
    sl_grid_str = ", ".join(f"{val:.2f}" for val in sweep.sl_grid)
    half_days = sweep.days / 2.0
    half_label = f"{int(half_days)}d" if half_days.is_integer() else f"{half_days:.1f}d"

    print()
    print(
        f"=== GabTrade Sweep | PullbackStrategy | {sweep.symbol} | "
        f"{sweep.timeframe} | okno {sweep.days} dni ({sweep.candles_count} świec) ==="
    )
    print(
        f"Mnożnik bazowy SL_ATR={sweep.base_sl_atr_mult:.2f} (siatka 1.0x/1.5x/2.0x: {sl_grid_str}) | "
        f"Bazowe RR={sweep.base_rr:.2f} | Podział P1/P2={half_label}/{half_label}"
    )
    print()

    header = (
        f"{'RR':>5} {'SL_ATR':>7} {'HTF':<12} {'TRANZ.':>7} {'WR%':>7} "
        f"{'SUMA R':>9} {'EXP R':>8} {'PF':>6} {'MAX DD':>8} {'P1/P2 (R)':>16}"
    )
    print(header)
    print("-" * len(header))

    top_rows = sweep.rows_sorted[:top_n]
    baseline_in_top = False
    for row in top_rows:
        suffix = "  [BAZA]" if row.is_baseline else ""
        if row.is_baseline:
            baseline_in_top = True
        print(_format_sweep_row(row, suffix=suffix))

    if not baseline_in_top:
        print("-" * len(header))
        rank_tag = (
            f"  [BAZA #{sweep.baseline_rank}/{len(sweep.rows_sorted)}]"
            if sweep.baseline_rank is not None
            else "  [BAZA spoza siatki]"
        )
        print(_format_sweep_row(sweep.baseline_row, suffix=rank_tag))
