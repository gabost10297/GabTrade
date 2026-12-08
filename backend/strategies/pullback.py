from collections.abc import Sequence
from typing import Any, Literal

from engine.models import (
    Candle,
    MarketProfile,
    RegimeType,
    SignalType,
    StrategyEvaluation,
    build_price_lines,
)

from .indicators import atr as calc_atr
from .indicators import ema_series
from .indicators import rsi as calc_rsi


class PullbackStrategy:
    name = "PullbackStrategy"

    def __init__(
        self,
        fast_period: int = 20,
        slow_period: int = 50,
        atr_period: int = 14,
        rsi_period: int = 14,
    ) -> None:
        self.fast_period = fast_period
        self.slow_period = slow_period
        self.atr_period = atr_period
        self.rsi_period = rsi_period

    def build_indicator_history(
        self, candles: Sequence[Candle], digits: int
    ) -> dict[str, list[dict[str, float | int]]]:
        closes = [c.close for c in candles]
        ema_fast = ema_series(closes, self.fast_period)
        ema_slow = ema_series(closes, self.slow_period)

        return {
            "ema_fast": [
                {"time": c.time, "value": round(val, digits)}
                for c, val in zip(candles, ema_fast)
            ],
            "ema_slow": [
                {"time": c.time, "value": round(val, digits)}
                for c, val in zip(candles, ema_slow)
            ],
        }

    @staticmethod
    def _evaluate_directional_setup(
        *,
        direction: Literal["BUY", "SELL"],
        last: Candle,
        profile: MarketProfile,
        ema_fast: float,
        atr: float,
        rsi: float,
        trend_sep: float,
        is_closed: bool,
        has_open_position: bool,
    ) -> tuple[SignalType, float, str, float | None, float | None, float | None]:
        is_buy = direction == "BUY"
        trend_label = "wzrostowy" if is_buy else "spadkowy"

        if has_open_position:
            return "WAIT", 0.0, "Aktywna otwarta pozycja — oczekiwanie na SL lub TP", None, None, None
        if not is_closed:
            return "WAIT", 0.0, f"Trend {trend_label} — oczekiwanie na zamknięcie świecy", None, None, None

        if is_buy:
            touched_pullback = last.low <= ema_fast + (0.25 * atr)
            rebound = last.close > ema_fast and last.close > last.open
            rsi_ok = 38.0 <= rsi <= 68.0
        else:
            touched_pullback = last.high >= ema_fast - (0.25 * atr)
            rebound = last.close < ema_fast and last.close < last.open
            rsi_ok = 32.0 <= rsi <= 62.0

        if not (touched_pullback and rebound and rsi_ok):
            waiting_reason = (
                "Trend wzrostowy — oczekiwanie na cofnięcie i odbicie od EMA20"
                if is_buy
                else "Trend spadkowy — oczekiwanie na korektę i odrzucenie od EMA20"
            )
            return "WAIT", 0.0, waiting_reason, None, None, None

        digits = profile.digits
        half_spread = last.spread / 2.0
        sign = 1.0 if is_buy else -1.0

        entry = round(last.close + (sign * half_spread), digits)
        anchor = min(last.low, ema_fast) if is_buy else max(last.high, ema_fast)
        stop_loss = round(anchor - (sign * profile.atr_sl_multiplier * atr), digits)
        risk = max((entry - stop_loss) * sign, 10 ** (-digits))
        take_profit = round(entry + (sign * risk * profile.risk_reward), digits)
        confidence = round(min(0.95, 0.60 + (trend_sep / max(atr, 1e-6)) * 0.12), 2)
        reason = (
            "Odbicie wzrostowe po cofnięciu do EMA20 (zamknięcie świecy)"
            if is_buy
            else "Odrzucenie spadkowe po korekcie do EMA20 (zamknięcie świecy)"
        )
        return direction, confidence, reason, entry, stop_loss, take_profit

    def evaluate(
        self,
        candles: Sequence[Candle],
        profile: MarketProfile,
        *,
        is_closed: bool = True,
        in_session: bool = True,
        has_open_position: bool = False,
    ) -> StrategyEvaluation:
        if not candles:
            raise ValueError(f"Brak świec do analizy dla {profile.symbol}")

        last = candles[-1]
        digits = profile.digits
        closes = [c.close for c in candles]

        ema_fast = round(ema_series(closes, self.fast_period)[-1], digits)
        ema_slow = round(ema_series(closes, self.slow_period)[-1], digits)
        atr = round(calc_atr(candles, self.atr_period), digits)
        rsi = round(calc_rsi(closes, self.rsi_period), 2)

        signal: SignalType = "WAIT"
        regime: RegimeType = "RANGING"
        confidence = 0.0
        reason = "Rozgrzewanie wskaźników"
        entry: float | None = None
        stop_loss: float | None = None
        take_profit: float | None = None
        price_lines: list[dict[str, Any]] = []

        if len(candles) >= self.slow_period:
            trend_sep = abs(ema_fast - ema_slow)
            min_sep = max(atr * 0.15, 10 ** (-digits))

            if not in_session:
                regime = "OUT_OF_SESSION"
                reason = (
                    f"Poza sesją ({profile.session_start}–{profile.session_end} "
                    f"{profile.timezone})"
                )
            elif last.spread > profile.max_spread:
                regime = "HIGH_SPREAD"
                reason = f"Spread ({last.spread}) przekracza limit ({profile.max_spread})"
            elif trend_sep >= min_sep:
                direction: Literal["BUY", "SELL"] = "BUY" if ema_fast > ema_slow else "SELL"
                regime = "TREND_UP" if direction == "BUY" else "TREND_DOWN"
                signal, confidence, reason, entry, stop_loss, take_profit = (
                    self._evaluate_directional_setup(
                        direction=direction,
                        last=last,
                        profile=profile,
                        ema_fast=ema_fast,
                        atr=atr,
                        rsi=rsi,
                        trend_sep=trend_sep,
                        is_closed=is_closed,
                        has_open_position=has_open_position,
                    )
                )
            else:
                regime = "RANGING"
                reason = "Brak wyraźnego trendu (EMA20 blisko EMA50)"

        if entry is not None and stop_loss is not None and take_profit is not None:
            price_lines = build_price_lines(
                entry,
                stop_loss,
                take_profit,
                entry_title=f"ENTRY ({signal})",
            )

        return StrategyEvaluation(
            symbol=profile.symbol,
            strategy=self.name,
            time=last.time,
            signal=signal,
            regime=regime,
            confidence=confidence,
            reason=reason,
            price=round(last.close, digits),
            spread=round(last.spread, digits),
            max_spread=profile.max_spread,
            atr=atr,
            ema_fast=ema_fast,
            ema_slow=ema_slow,
            rsi=rsi,
            entry=entry,
            stop_loss=stop_loss,
            take_profit=take_profit,
            risk_reward=profile.risk_reward,
            overlays={
                "ema_fast_point": {"time": last.time, "value": ema_fast},
                "ema_slow_point": {"time": last.time, "value": ema_slow},
                "price_lines": price_lines,
            },
        )
