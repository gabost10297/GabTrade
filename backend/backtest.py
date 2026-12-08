#!/usr/bin/env python3
"""Backtester strategii GabTrade oparty o lokalny magazyn SQLite (CandleStore) i API Binance."""

import argparse
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from backtesting import (
    SymbolBacktestResult,
    fetch_spread_for_backtest,
    print_report,
    run_symbol_backtest,
    sync_symbol_history,
)
from engine.binance_client import BinanceRestClient
from engine.candle_store import DEFAULT_RETENTION_DAYS, CandleStore
from engine.markets import load_market_profiles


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
        help="Lista symboli do testu (domyślnie wszystkie z config/markets.yaml).",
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
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    config_path = BACKEND_DIR / "config" / "markets.yaml"
    profiles = load_market_profiles(config_path)

    selected_symbols = (
        [s.upper() for s in args.symbols] if args.symbols else list(profiles.keys())
    )
    unknown = [s for s in selected_symbols if s not in profiles]
    if unknown:
        raise SystemExit(f"Nieznane symbole w markets.yaml: {', '.join(unknown)}")

    retention_days = max(1, args.retention_days)
    test_days = max(1, min(args.days, retention_days))
    if args.days > retention_days:
        print(
            f"[info] Przycięto --days ({args.days}) do okna retencji ({retention_days} dni)."
        )

    client = BinanceRestClient(timeout_sec=10.0, user_agent="GabTrade-Backtest/0.2.0")

    with CandleStore(db_path=args.db_path, retention_days=retention_days) as store:
        if not args.offline:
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

            pruned = store.prune_expired(retention_days=retention_days)
            if pruned > 0:
                print(f"Retencja ({retention_days} dni): usunięto {pruned} wygasłych świec.")

        now_sec = int(time.time())
        start_sec = now_sec - (test_days * 86_400)

        results: list[SymbolBacktestResult] = []
        for sym in selected_symbols:
            candles = store.load_candles(
                symbol=sym,
                timeframe=args.timeframe,
                start_time=start_sec,
            )
            results.append(
                run_symbol_backtest(
                    profile=profiles[sym],
                    candles=candles,
                    strategy_name=args.strategy,
                )
            )

        print(
            f"\nBaza SQLite: {store.db_path} ({store.file_size_mb():.2f} MB | "
            f"retencja: {retention_days} dni)"
        )

    print_report(
        results=results,
        timeframe=args.timeframe,
        days=test_days,
        strategy_name=args.strategy,
        show_trades=args.show_trades,
    )


if __name__ == "__main__":
    main()
