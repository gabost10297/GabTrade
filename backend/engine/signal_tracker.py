from collections import deque
from datetime import datetime
from typing import Any

from .models import (
    Candle,
    SignalLogEntry,
    StrategyEvaluation,
    build_price_lines,
)

SECONDS_PER_DAY = 86_400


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


def eod_offset_seconds(eod_close_utc: str | None) -> int | None:
    parsed = parse_hhmm_utc(eod_close_utc)
    if parsed is None:
        return None
    hour, minute = parsed
    return (hour * 3600) + (minute * 60)


def should_close_eod_utc(
    open_time: int,
    candle_time: int,
    eod_offset_sec: int | None,
) -> bool:
    """Sprawdza, czy świeca osiąga lub przekracza najbliższą godzinę EOD UTC po otwarciu pozycji."""
    if eod_offset_sec is None or candle_time <= open_time:
        return False
    day_idx = ((open_time - eod_offset_sec) // SECONDS_PER_DAY) + 1
    next_eod_ts = (day_idx * SECONDS_PER_DAY) + eod_offset_sec
    return candle_time >= next_eod_ts


def close_signal_on_candle_close(
    entry: SignalLogEntry,
    candle: Candle,
    digits: int,
    risk_points: float,
) -> None:
    """Zamyka otwartą pozycję po cenie close świecy z uwzględnieniem połowy spreadu (EOD_CLOSE)."""
    half_spread = candle.spread / 2.0
    sign = 1.0 if entry.signal == "BUY" else -1.0
    exit_price = round(candle.close - (sign * half_spread), digits)
    pnl_points_raw = (exit_price - entry.entry) * sign
    pnl_r_raw = pnl_points_raw / risk_points if risk_points > 0.0 else 0.0

    entry.outcome = "EOD_CLOSE"
    entry.exit_price = exit_price
    entry.resolved_time = candle.time
    entry.closed_at = candle.time
    entry.is_time_exit = True
    entry.pnl_points = round(pnl_points_raw, digits)
    entry.pnl_r = round(pnl_r_raw, 4)


def build_signal_entry(
    evaluation: StrategyEvaluation,
    *,
    profile_id: str | None = None,
    profile_label: str | None = None,
    eod_close_utc: str | None = None,
) -> SignalLogEntry | None:
    if evaluation.signal == "WAIT":
        return None
    if (
        evaluation.entry is None
        or evaluation.stop_loss is None
        or evaluation.take_profit is None
    ):
        return None

    eff_pid = profile_id if profile_id is not None else evaluation.profile_id
    eff_plabel = profile_label if profile_label is not None else evaluation.profile_label
    eff_eod = eod_close_utc if eod_close_utc is not None else evaluation.eod_close_utc

    if evaluation.entry > 0:
        sl_pct = round(
            abs(evaluation.entry - evaluation.stop_loss) / evaluation.entry * 100.0,
            2,
        )
        tp_pct = round(
            abs(evaluation.take_profit - evaluation.entry) / evaluation.entry * 100.0,
            2,
        )
    else:
        sl_pct = 0.0
        tp_pct = 0.0

    entry_id = (
        f"{evaluation.symbol}-{eff_pid}-{evaluation.time}-{evaluation.signal}"
        if eff_pid
        else f"{evaluation.symbol}-{evaluation.time}-{evaluation.signal}"
    )

    return SignalLogEntry(
        id=entry_id,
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
        profile_id=eff_pid,
        profile_label=eff_plabel,
        eod_close_utc=eff_eod,
        sl_pct=sl_pct,
        tp_pct=tp_pct,
    )


def resolve_signal_on_candle(
    entry: SignalLogEntry,
    candle: Candle,
    digits: int,
    break_even_r: float | None = None,
    eod_close_utc: str | None = None,
) -> bool:
    """Rozlicza otwartą pozycję z uwzględnieniem kosztu spreadu, opcjonalnego Break-Even i EOD UTC."""
    if entry.outcome != "OPEN" or candle.time <= entry.time:
        return False

    half_spread = candle.spread / 2.0

    if entry.signal == "BUY":
        bid_low = candle.low - half_spread
        bid_high = candle.high - half_spread
        hit_sl = bid_low <= entry.stop_loss
        hit_tp = bid_high >= entry.take_profit
        best_exit = bid_high
        sign = 1.0
    else:  # SELL
        ask_high = candle.high + half_spread
        ask_low = candle.low + half_spread
        hit_sl = ask_high >= entry.stop_loss
        hit_tp = ask_low <= entry.take_profit
        best_exit = ask_low
        sign = -1.0

    # Konserwatywna kolejność: najpierw sprawdzamy bieżący SL (pierwotny lub przestawiony na BE)
    if hit_sl:
        if entry.is_breakeven:
            entry.outcome = "BE"
            entry.exit_price = entry.stop_loss
            entry.resolved_time = candle.time
            entry.closed_at = candle.time
            entry.pnl_points = 0.0
            entry.pnl_r = 0.0
            return True

        entry.outcome = "LOSS"
        entry.exit_price = entry.stop_loss
        entry.resolved_time = candle.time
        entry.closed_at = candle.time
        entry.pnl_points = round((entry.stop_loss - entry.entry) * sign, digits)
        entry.pnl_r = -1.0
        return True

    if hit_tp:
        entry.outcome = "WIN"
        entry.exit_price = entry.take_profit
        entry.resolved_time = candle.time
        entry.closed_at = candle.time
        entry.pnl_points = round((entry.take_profit - entry.entry) * sign, digits)
        entry.pnl_r = round(entry.risk_reward, 2)
        return True

    # Po sprawdzeniu pierwotnego SL i TP: aktywacja Break-Even po osiągnięciu +break_even_r * risk
    if (
        not entry.is_breakeven
        and break_even_r is not None
        and break_even_r > 0.0
    ):
        risk = (entry.entry - entry.stop_loss) * sign
        if risk > 0.0 and ((best_exit - entry.entry) * sign) >= (break_even_r * risk) - 1e-9:
            entry.stop_loss = entry.entry
            entry.is_breakeven = True

    eff_eod = eod_close_utc if eod_close_utc is not None else entry.eod_close_utc
    eod_offset = eod_offset_seconds(eff_eod)
    if eod_offset is not None and should_close_eod_utc(entry.time, candle.time, eod_offset):
        risk_pts = max(abs(entry.entry - entry.stop_loss), 10 ** (-digits))
        close_signal_on_candle_close(entry, candle, digits, risk_pts)
        return True

    return False


class SignalTracker:
    """Zarządza dziennikiem sygnałów oraz rozliczaniem aktywnych pozycji."""

    def __init__(
        self,
        max_entries: int = 50,
        break_even_r: float | None = None,
        eod_close_utc: str | None = None,
    ) -> None:
        self._max_entries = max_entries
        self._break_even_r = break_even_r
        self._eod_close_utc = eod_close_utc
        self._entries: deque[SignalLogEntry] = deque(maxlen=max_entries)

    def clear(self) -> None:
        self._entries.clear()

    def extend_sorted(self, entries: list[SignalLogEntry]) -> None:
        deduped: dict[str, SignalLogEntry] = {item.id: item for item in entries}
        ordered = sorted(deduped.values(), key=lambda item: (item.time, item.symbol))
        open_items = [item for item in ordered if item.outcome == "OPEN"]
        closed_items = [item for item in ordered if item.outcome != "OPEN"]
        closed_quota = max(0, self._max_entries - len(open_items))
        kept_closed = closed_items[-closed_quota:] if closed_quota > 0 else []
        merged = sorted(
            kept_closed + open_items,
            key=lambda item: (item.time, item.symbol),
        )
        for item in merged[-self._max_entries :]:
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
            if entry.symbol == symbol and resolve_signal_on_candle(
                entry,
                candle,
                digits,
                break_even_r=self._break_even_r,
                eod_close_utc=self._eod_close_utc,
            ):
                resolved.append(entry)
        return resolved

    def get_entries(self) -> list[SignalLogEntry]:
        return list(self._entries)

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
        evaluation.risk_reward = open_sig.risk_reward
        evaluation.overlays["price_lines"] = build_price_lines(
            open_sig.entry,
            open_sig.stop_loss,
            open_sig.take_profit,
            entry_title=f"ACTIVE {open_sig.signal}",
            sl_title="BE" if open_sig.is_breakeven else "SL",
        )
        return evaluation

    def get_log(self, limit: int = 30) -> list[dict[str, Any]]:
        ordered = sorted(
            self._entries,
            key=lambda item: (item.time, item.symbol),
            reverse=True,
        )
        return [item.to_dict() for item in ordered[:limit]]
