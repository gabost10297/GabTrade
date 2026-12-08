from collections import deque
from typing import Any

from .models import (
    Candle,
    SignalLogEntry,
    StrategyEvaluation,
    build_price_lines,
)


def build_signal_entry(evaluation: StrategyEvaluation) -> SignalLogEntry | None:
    if evaluation.signal == "WAIT":
        return None
    if (
        evaluation.entry is None
        or evaluation.stop_loss is None
        or evaluation.take_profit is None
    ):
        return None

    return SignalLogEntry(
        id=f"{evaluation.symbol}-{evaluation.time}-{evaluation.signal}",
        time=evaluation.time,
        symbol=evaluation.symbol,
        strategy=evaluation.strategy,
        signal=evaluation.signal,
        entry=evaluation.entry,
        stop_loss=evaluation.stop_loss,
        take_profit=evaluation.take_profit,
        risk_reward=evaluation.risk_reward,
        confidence=evaluation.confidence,
        reason=evaluation.reason,
    )


def resolve_signal_on_candle(
    entry: SignalLogEntry, candle: Candle, digits: int
) -> bool:
    """Rozlicza otwartą pozycję z uwzględnieniem kosztu spreadu (wyjście po Bid/Ask)."""
    if entry.outcome != "OPEN" or candle.time <= entry.time:
        return False

    half_spread = candle.spread / 2.0

    if entry.signal == "BUY":
        bid_low = candle.low - half_spread
        bid_high = candle.high - half_spread
        hit_sl = bid_low <= entry.stop_loss
        hit_tp = bid_high >= entry.take_profit
        sign = 1.0
    else:  # SELL
        ask_high = candle.high + half_spread
        ask_low = candle.low + half_spread
        hit_sl = ask_high >= entry.stop_loss
        hit_tp = ask_low <= entry.take_profit
        sign = -1.0

    # Konserwatywna kolejność: przy jednoczesnym dotknięciu SL i TP w tej samej świecy wygrywa SL
    if hit_sl:
        entry.outcome = "LOSS"
        entry.exit_price = entry.stop_loss
        entry.resolved_time = candle.time
        entry.pnl_points = round((entry.stop_loss - entry.entry) * sign, digits)
        entry.pnl_r = -1.0
        return True

    if hit_tp:
        entry.outcome = "WIN"
        entry.exit_price = entry.take_profit
        entry.resolved_time = candle.time
        entry.pnl_points = round((entry.take_profit - entry.entry) * sign, digits)
        entry.pnl_r = round(entry.risk_reward, 2)
        return True

    return False


class SignalTracker:
    """Zarządza dziennikiem sygnałów oraz rozliczaniem aktywnych pozycji."""

    def __init__(self, max_entries: int = 50) -> None:
        self._max_entries = max_entries
        self._entries: deque[SignalLogEntry] = deque(maxlen=max_entries)

    def clear(self) -> None:
        self._entries.clear()

    def extend_sorted(self, entries: list[SignalLogEntry]) -> None:
        ordered = sorted(entries, key=lambda item: (item.time, item.symbol))
        for item in ordered[-self._max_entries :]:
            self._entries.append(item)

    def get_open_signal(self, symbol: str) -> SignalLogEntry | None:
        for entry in reversed(self._entries):
            if entry.symbol == symbol and entry.outcome == "OPEN":
                return entry
        return None

    def resolve_open_signals(
        self, symbol: str, candle: Candle, digits: int
    ) -> list[SignalLogEntry]:
        resolved: list[SignalLogEntry] = []
        for entry in self._entries:
            if entry.symbol == symbol and resolve_signal_on_candle(entry, candle, digits):
                resolved.append(entry)
        return resolved

    def record(self, evaluation: StrategyEvaluation) -> SignalLogEntry | None:
        if self.get_open_signal(evaluation.symbol) is not None:
            return None
        entry = build_signal_entry(evaluation)
        if entry is None:
            return None
        if any(existing.id == entry.id for existing in self._entries):
            return None
        self._entries.append(entry)
        return entry

    def attach_active_position_overlays(
        self, evaluation: StrategyEvaluation
    ) -> StrategyEvaluation:
        if evaluation.entry is not None:
            return evaluation
        open_sig = self.get_open_signal(evaluation.symbol)
        if open_sig is None:
            return evaluation

        evaluation.entry = open_sig.entry
        evaluation.stop_loss = open_sig.stop_loss
        evaluation.take_profit = open_sig.take_profit
        evaluation.overlays["price_lines"] = build_price_lines(
            open_sig.entry,
            open_sig.stop_loss,
            open_sig.take_profit,
            entry_title=f"ACTIVE {open_sig.signal}",
        )
        return evaluation

    def get_log(self, limit: int = 30) -> list[dict[str, Any]]:
        ordered = sorted(
            self._entries,
            key=lambda item: (item.time, item.symbol),
            reverse=True,
        )
        return [item.to_dict() for item in ordered[:limit]]
