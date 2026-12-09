#!/usr/bin/env python3
"""Backtester strategii GabTrade oparty o lokalny magazyn SQLite (CandleStore) i API Binance."""

import argparse
from dataclasses import replace
from datetime import datetime
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from backtesting import (
    HTF_MODES,
    SymbolBacktestResult,
    align_h1_biases_to_candles,
    build_htf_bias_table,
    fetch_spread_for_backtest,
    load_h1_candles_for_base,
    parse_hhmm_utc,
    print_ablation_report,
    print_report,
    print_sweep_report,
    run_parameter_sweep,
    run_symbol_backtest,
    sync_symbol_history,
)
from engine.binance_client import BinanceRestClient
from engine.candle_store import DEFAULT_RETENTION_DAYS, CandleStore, resolve_db_path
from engine.markets import load_market_profiles
from strategies import PullbackStrategy, create_strategy

ABLATION_VARIANTS: list[tuple[str, dict[str, bool | float]]] = [
    ("baseline", {"use_ema200": False, "min_adx": 0.0, "min_sep_atr": 0.15, "use_ema50_slope": False}),
    ("only_ema200", {"use_ema200": True, "min_adx": 0.0, "min_sep_atr": 0.15, "use_ema50_slope": False}),
    ("only_adx20", {"use_ema200": False, "min_adx": 20.0, "min_sep_atr": 0.15, "use_ema50_slope": False}),
    ("only_adx16", {"use_ema200": False, "min_adx": 16.0, "min_sep_atr": 0.15, "use_ema50_slope": False}),
    ("only_slope50", {"use_ema200": False, "min_adx": 0.0, "min_sep_atr": 0.15, "use_ema50_slope": True}),
    ("only_sep025", {"use_ema200": False, "min_adx": 0.0, "min_sep_atr": 0.25, "use_ema50_slope": False}),
    ("only_sep040", {"use_ema200": False, "min_adx": 0.0, "min_sep_atr": 0.40, "use_ema50_slope": False}),
    ("stage1_all", {"use_ema200": True, "min_adx": 20.0, "min_sep_atr": 0.40, "use_ema50_slope": True}),
]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Backtest strategii GabTrade z lokalną bazą SQLite i retencją."
    )
    parser.add_argument(
        "--days",
        type=int,
        default=180,
        help="Okno historii do analizy w dniach (domyślnie: 180).",
    )
    parser.add_argument(
        "--retention-days",
        type=int,
        default=DEFAULT_RETENTION_DAYS,
        help=f"Okres retencji świec w SQLite w dniach (domyślnie: {DEFAULT_RETENTION_DAYS}).",
    )
    parser.add_argument(
        "--timeframe",
        choices=["M5", "M15", "H1"],
        default="M5",
        help="Interwał świec (domyślnie: M5).",
    )
    parser.add_argument(
        "--symbols",
        nargs="+",
        default=None,
        help="Lista symboli do testu (domyślnie aktywne rynki z signals_enabled=true w config/markets.yaml).",
    )
    parser.add_argument(
        "--strategy",
        default="PullbackStrategy",
        help="Nazwa strategii z STRATEGY_REGISTRY (domyślnie: PullbackStrategy).",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Uruchamia backtest wyłącznie na lokalnej bazie SQLite bez odpytywania Binance.",
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="Opcjonalna ścieżka do pliku bazy SQLite.",
    )
    parser.add_argument(
        "--show-trades",
        type=int,
        default=0,
        help="Wyświetl N ostatnich zamkniętych transakcji (domyślnie: 0).",
    )
    parser.add_argument(
        "--ablation",
        action="store_true",
        help="Uruchamia badanie ablacyjne filtrów PullbackStrategy na lokalnym CandleStore (--offline).",
    )
    parser.add_argument(
        "--sweep",
        action="store_true",
        help="Uruchamia sweep siatki 3x3x3 (RR x SL_ATR x HTF) z podziałem P1/P2.",
    )
    parser.add_argument(
        "--fee-bps",
        type=float,
        default=0.0,
        help="Jednostronna opłata transakcyjna w bps (round-trip = 2 * fee_bps, domyślnie: 0.0).",
    )
    parser.add_argument(
        "--be-r",
        type=float,
        default=0.0,
        help="Próg aktywacji Break-Even w jednostkach R (0 wyłącza BE, domyślnie: 0.0).",
    )
    parser.add_argument(
        "--us500-start",
        default=None,
        help="Tymczasowo nadpisuje session_start dla US500 (np. 09:45 lub 10:00).",
    )
    parser.add_argument(
        "--max-hold-hours",
        type=float,
        default=0.0,
        help="Maksymalny czas utrzymania pozycji w godzinach (0.0 wyłącza zamknięcie czasowe).",
    )
    parser.add_argument(
        "--htf-filter",
        choices=["off", "h1_ema20_50", "h1_ema200", "h1_ema50_200", "h1_ema20_50_200"],
        default=None,
        help="Opcjonalne nadpisanie htf_filter z markets.yaml dla testowanych symboli.",
    )
    parser.add_argument(
        "--sl-atr",
        type=float,
        default=None,
        help="Opcjonalne nadpisanie mnożnika SL (sl_atr_mult) z markets.yaml.",
    )
    parser.add_argument(
        "--rr",
        type=float,
        default=None,
        help="Opcjonalne nadpisanie Risk:Reward (rr) z markets.yaml.",
    )
    parser.add_argument(
        "--session-end",
        default=None,
        help="Opcjonalne nadpisanie końca sesji nowych wejść (HH:MM w strefie rynku).",
    )
    parser.add_argument(
        "--eod-close-utc",
        default=None,
        help="Opcjonalne zamknięcie otwartej pozycji o zadanej godzinie UTC (HH:MM, np. 21:30).",
    )
    parser.add_argument(
        "--swap-bps-buy",
        type=float,
        default=0.0,
        help="Koszt/kredyt swapowy w bps za każdą rolkę 22:00 UTC dla BUY (>0 koszt, <0 zysk).",
    )
    parser.add_argument(
        "--swap-bps-sell",
        type=float,
        default=0.0,
        help="Koszt/kredyt swapowy w bps za każdą rolkę 22:00 UTC dla SELL (>0 koszt, <0 zysk).",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    config_path = BACKEND_DIR / "config" / "markets.yaml"
    profiles = load_market_profiles(config_path)

    if args.symbols:
        selected_symbols = [s.upper() for s in args.symbols]
    else:
        selected_symbols = [
            sym for sym, prof in profiles.items() if prof.signals_enabled
        ] or list(profiles.keys())
    unknown = [s for s in selected_symbols if s not in profiles]
    if unknown:
        raise SystemExit(f"Nieznane symbole w markets.yaml: {', '.join(unknown)}")

    retention_days = max(1, args.retention_days)
    test_days = max(1, min(args.days, retention_days))
    if args.days > retention_days:
        print(
            f"[info] Przycięto --days ({args.days}) do okna retencji ({retention_days} dni)."
        )

    if args.fee_bps < 0.0:
        raise SystemExit("Parametr --fee-bps nie może być ujemny.")
    if args.be_r < 0.0:
        raise SystemExit("Parametr --be-r nie może być ujemny.")
    if args.max_hold_hours < 0.0:
        raise SystemExit("Parametr --max-hold-hours nie może być ujemny.")
    if args.sl_atr is not None and args.sl_atr <= 0.0:
        raise SystemExit("Parametr --sl-atr musi być dodatni.")
    if args.rr is not None and args.rr <= 0.0:
        raise SystemExit("Parametr --rr musi być dodatni.")

    if args.us500_start is not None:
        try:
            parsed_start = datetime.strptime(args.us500_start.strip(), "%H:%M")
        except ValueError as exc:
            raise SystemExit(
                f"Nieprawidłowy format --us500-start ({args.us500_start}); oczekiwano HH:MM."
            ) from exc
        normalized_start = parsed_start.strftime("%H:%M")
        if "US500" in profiles:
            profiles["US500"] = replace(profiles["US500"], session_start=normalized_start)

    normalized_session_end: str | None = None
    if args.session_end is not None:
        try:
            parsed_end = datetime.strptime(args.session_end.strip(), "%H:%M")
        except ValueError as exc:
            raise SystemExit(
                f"Nieprawidłowy format --session-end ({args.session_end}); oczekiwano HH:MM."
            ) from exc
        normalized_session_end = parsed_end.strftime("%H:%M")

    normalized_eod_close: str | None = None
    if args.eod_close_utc is not None:
        try:
            parsed_eod = parse_hhmm_utc(args.eod_close_utc)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        if parsed_eod is not None:
            normalized_eod_close = f"{parsed_eod[0]:02d}:{parsed_eod[1]:02d}"

    for sym in selected_symbols:
        prof = profiles[sym]
        prof_updates: dict[str, object] = {}
        if args.htf_filter is not None:
            prof_updates["htf_filter"] = args.htf_filter
        if args.sl_atr is not None:
            prof_updates["sl_atr_mult"] = args.sl_atr
            prof_updates["atr_sl_multiplier"] = args.sl_atr
        if args.rr is not None:
            prof_updates["risk_reward"] = args.rr
        if normalized_session_end is not None:
            prof_updates["session_end"] = normalized_session_end
        if prof_updates:
            profiles[sym] = replace(prof, **prof_updates)

    override_parts: list[str] = []
    if args.htf_filter is not None:
        override_parts.append(f"htf={args.htf_filter}")
    if args.sl_atr is not None:
        override_parts.append(f"sl_atr={args.sl_atr:.2f}")
    if args.rr is not None:
        override_parts.append(f"rr={args.rr:.2f}")
    if normalized_session_end is not None:
        override_parts.append(f"session_end={normalized_session_end}")
    if normalized_eod_close is not None:
        override_parts.append(f"eod_close={normalized_eod_close} UTC")
    if args.swap_bps_buy != 0.0 or args.swap_bps_sell != 0.0:
        override_parts.append(
            f"swap_buy={args.swap_bps_buy:+.2f}bps, swap_sell={args.swap_bps_sell:+.2f}bps"
        )
    overrides_summary = " | ".join(override_parts) if override_parts else None

    break_even_r: float | None = args.be_r if args.be_r > 0.0 else None

    if args.ablation and args.sweep:
        raise SystemExit("Nie można jednocześnie uruchomić --ablation i --sweep.")
    if (args.ablation or args.sweep) and args.strategy != PullbackStrategy.name:
        mode_flag = "--ablation" if args.ablation else "--sweep"
        raise SystemExit(
            f"Tryb {mode_flag} obsługuje wyłącznie strategię {PullbackStrategy.name}."
        )

    offline_mode = args.offline or args.ablation
    db_file = resolve_db_path(args.db_path)
    read_only = offline_mode and db_file.exists()

    client = BinanceRestClient(timeout_sec=10.0, user_agent="GabTrade-Backtest/0.2.0")

    needs_h1 = args.sweep or any(
        profiles[sym].htf_filter != "off" for sym in selected_symbols
    )

    with CandleStore(
        db_path=args.db_path,
        retention_days=retention_days,
        read_only=read_only,
    ) as store:
        if not offline_mode:
            print(f"Synchronizacja danych z Binance -> {store.db_path}")
            for sym in selected_symbols:
                profile = profiles[sym]
                spread = fetch_spread_for_backtest(profile, client=client)
                added = sync_symbol_history(
                    store=store,
                    profile=profile,
                    timeframe=args.timeframe,
                    target_days=test_days,
                    spread=spread,
                    client=client,
                )
                print(f"  {sym}: dopisano {added} świec.")
                if (args.sweep or profile.htf_filter != "off") and args.timeframe != "H1":
                    h1_days = min(retention_days, test_days + 10)
                    h1_added = sync_symbol_history(
                        store=store,
                        profile=profile,
                        timeframe="H1",
                        target_days=h1_days,
                        spread=spread,
                        client=client,
                    )
                    print(f"  {sym} (H1): dopisano {h1_added} świec.")

            pruned = store.prune_expired(retention_days=retention_days)
            if pruned > 0:
                print(f"Retencja ({retention_days} dni): usunięto {pruned} wygasłych świec.")

        now_sec = int(time.time())
        start_sec = now_sec - (test_days * 86_400)

        candles_by_symbol = {
            sym: store.load_candles(
                symbol=sym,
                timeframe=args.timeframe,
                start_time=start_sec,
            )
            for sym in selected_symbols
        }
        h1_candles_by_symbol = (
            {
                sym: (
                    candles_by_symbol[sym]
                    if args.timeframe == "H1"
                    else load_h1_candles_for_base(
                        store=store,
                        symbol=sym,
                        base_candles=candles_by_symbol[sym],
                        base_timeframe=args.timeframe,
                    )
                )
                for sym in selected_symbols
                if args.sweep or profiles[sym].htf_filter != "off"
            }
            if needs_h1
            else {}
        )

        be_label = f"{break_even_r:.2f}R" if break_even_r is not None else "OFF"
        hold_label = f"{args.max_hold_hours:.1f}h" if args.max_hold_hours > 0.0 else "OFF"
        eod_label = f"{normalized_eod_close} UTC" if normalized_eod_close else "OFF"
        us500_start_label = profiles["US500"].session_start if "US500" in profiles else "—"
        print(
            f"\nBaza SQLite: {store.db_path} ({store.file_size_mb():.2f} MB | "
            f"retencja: {retention_days} dni)"
        )
        print(
            f"Parametry symulacji: BE={be_label} | max_hold={hold_label} | eod_close={eod_label} | "
            f"fee={args.fee_bps:.2f} bps/strona ({2.0 * args.fee_bps:.2f} bps RT) | "
            f"swap_buy/sell={args.swap_bps_buy:+.2f}/{args.swap_bps_sell:+.2f} bps/noc | "
            f"US500 session_start={us500_start_label}"
        )

    if args.ablation:
        variant_results: list[tuple[str, list[SymbolBacktestResult]]] = []
        for variant_name, params in ABLATION_VARIANTS:
            strategy = create_strategy(args.strategy, **params)
            res_list = [
                run_symbol_backtest(
                    profile=profiles[sym],
                    candles=candles_by_symbol[sym],
                    strategy_name=args.strategy,
                    strategy=strategy,
                    break_even_r=break_even_r,
                    fee_bps=args.fee_bps,
                    max_hold_hours=args.max_hold_hours,
                    eod_close_utc=normalized_eod_close,
                    swap_bps_buy=args.swap_bps_buy,
                    swap_bps_sell=args.swap_bps_sell,
                )
                for sym in selected_symbols
            ]
            variant_results.append((variant_name, res_list))

        print_ablation_report(
            variant_results=variant_results,
            symbols=selected_symbols,
            timeframe=args.timeframe,
            days=test_days,
            strategy_name=args.strategy,
        )
        return

    if args.sweep:
        for sym in selected_symbols:
            base_candles = candles_by_symbol[sym]
            htf_bias_table = build_htf_bias_table(
                base_candles=base_candles,
                base_timeframe=args.timeframe,
                h1_candles=h1_candles_by_symbol[sym],
            )
            sweep_result = run_parameter_sweep(
                profile=profiles[sym],
                candles=base_candles,
                timeframe=args.timeframe,
                days=test_days,
                htf_bias_table=htf_bias_table,
                strategy_name=args.strategy,
                break_even_r=break_even_r,
                fee_bps=args.fee_bps,
                max_hold_hours=args.max_hold_hours,
                eod_close_utc=normalized_eod_close,
                swap_bps_buy=args.swap_bps_buy,
                swap_bps_sell=args.swap_bps_sell,
            )
            print_sweep_report(sweep_result, top_n=12)
        return

    results = []
    for sym in selected_symbols:
        profile = profiles[sym]
        htf_biases = None
        if profile.htf_filter != "off":
            if profile.htf_filter not in HTF_MODES:
                raise SystemExit(f"Nieznany htf_filter dla {sym}: {profile.htf_filter}")
            htf_biases = align_h1_biases_to_candles(
                base_candles=candles_by_symbol[sym],
                base_timeframe=args.timeframe,
                h1_candles=h1_candles_by_symbol.get(sym, []),
                mode=profile.htf_filter,
            )
        results.append(
            run_symbol_backtest(
                profile=profile,
                candles=candles_by_symbol[sym],
                strategy_name=args.strategy,
                break_even_r=break_even_r,
                fee_bps=args.fee_bps,
                htf_biases=htf_biases,
                max_hold_hours=args.max_hold_hours,
                eod_close_utc=normalized_eod_close,
                swap_bps_buy=args.swap_bps_buy,
                swap_bps_sell=args.swap_bps_sell,
            )
        )

    print_report(
        results=results,
        timeframe=args.timeframe,
        days=test_days,
        strategy_name=args.strategy,
        show_trades=args.show_trades,
        overrides_summary=overrides_summary,
    )


if __name__ == "__main__":
    main()
