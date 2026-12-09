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

from .indicators import adx as calc_adx
from .indicators import atr as calc_atr
from .indicators import ema_series
from .indicators import rsi as calc_rsi


class PullbackStrategy:
    name = "PullbackStrategy"

    def __init__(
        self,
        fast_period: int = 20,
        slow_period: int = 50,
        trend_period: int = 200,
        atr_period: int = 14,
        rsi_period: int = 14,
        adx_period: int = 14,
        use_ema200: bool = True,
        min_adx: float = 0.0,
        min_sep_atr: float = 0.15,
        use_ema50_slope: bool = False,
        rr_override: float | None = None,
        sl_atr_mult: float | None = None,
    ) -> None:
        if rr_override is not None and rr_override <= 0.0:
            raise ValueError(f"rr_override musi być dodatnie (otrzymano {rr_override})")
        if sl_atr_mult is not None and sl_atr_mult <= 0.0:
            raise ValueError(f"sl_atr_mult musi być dodatnie (otrzymano {sl_atr_mult})")
        self.fast_period = fast_period
        self.slow_period = slow_period
        self.trend_period = trend_period
        self.atr_period = atr_period
        self.rsi_period = rsi_period
        self.adx_period = adx_period
        self.use_ema200 = use_ema200
        self.min_adx = min_adx
        self.min_sep_atr = min_sep_atr
        self.use_ema50_slope = use_ema50_slope
        self.rr_override = rr_override
        self.sl_atr_mult = sl_atr_mult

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
        ema_trend: float,
        use_ema200: bool = True,
        atr: float,
        rsi: float,
        trend_sep: float,
        is_closed: bool,
        has_open_position: bool,
        htf_bias: str | None = None,
        rr_override: float | None = None,
        sl_atr_mult: float | None = None,
    ) -> tuple[SignalType, float, str, float | None, float | None, float | None]:
        is_buy = direction == "BUY"
        trend_label = "wzrostowy" if is_buy else "spadkowy"

        if has_open_position:
            return "WAIT", 0.0, "Aktywna otwarta pozycja — oczekiwanie na SL lub TP", None, None, None
        if not is_closed:
            return "WAIT", 0.0, f"Trend {trend_label} — oczekiwanie na zamknięcie świecy", None, None, None

        if htf_bias == "NEUTRAL":
            return "WAIT", 0.0, "Filtr HTF neutralny (NEUTRAL) — brak sygnału", None, None, None
        if htf_bias == "UP" and not is_buy:
            return "WAIT", 0.0, "Filtr HTF (UP) blokuje sygnał SELL", None, None, None
        if htf_bias == "DOWN" and is_buy:
            return "WAIT", 0.0, "Filtr HTF (DOWN) blokuje sygnał BUY", None, None, None

        if use_ema200:
            trend_aligned = last.close > ema_trend if is_buy else last.close < ema_trend
            if not trend_aligned:
                ema_reason = (
                    f"Trend wzrostowy — cena poniżej EMA200 ({round(ema_trend, profile.digits)})"
                    if is_buy
                    else f"Trend spadkowy — cena powyżej EMA200 ({round(ema_trend, profile.digits)})"
                )
                return "WAIT", 0.0, ema_reason, None, None, None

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
        effective_sl_mult = sl_atr_mult if sl_atr_mult is not None else profile.sl_atr_mult
        effective_rr = rr_override if rr_override is not None else profile.risk_reward

        entry = round(last.close + (sign * half_spread), digits)
        anchor = min(last.low, ema_fast) if is_buy else max(last.high, ema_fast)
        stop_loss = round(anchor - (sign * effective_sl_mult * atr), digits)
        risk = max((entry - stop_loss) * sign, 10 ** (-digits))
        take_profit = round(entry + (sign * risk * effective_rr), digits)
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
        htf_bias: str | None = None,
        sl_atr_mult: float | None = None,
    ) -> StrategyEvaluation:
        if not candles:
            raise ValueError(f"Brak świec do analizy dla {profile.symbol}")
        if htf_bias not in (None, "UP", "DOWN", "NEUTRAL"):
            raise ValueError(f"Nieprawidłowa wartość htf_bias: {htf_bias}")
        if sl_atr_mult is not None and sl_atr_mult <= 0.0:
            raise ValueError(f"sl_atr_mult musi być dodatnie (otrzymano {sl_atr_mult})")

        effective_rr = (
            self.rr_override if self.rr_override is not None else profile.risk_reward
        )
        effective_sl_atr_mult = sl_atr_mult if sl_atr_mult is not None else self.sl_atr_mult

        last = candles[-1]
        digits = profile.digits
        closes = [c.close for c in candles]

        ema_fast_series = ema_series(closes, self.fast_period)
        ema_slow_series = ema_series(closes, self.slow_period)

        ema_fast = round(ema_fast_series[-1], digits)
        ema_slow = round(ema_slow_series[-1], digits)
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

        min_warmup = max(self.slow_period, self.trend_period, self.adx_period * 2, 6)

        if not in_session:
            regime = "OUT_OF_SESSION"
            reason = (
                f"Poza sesją ({profile.session_start}–{profile.session_end} "
                f"{profile.timezone})"
            )
        elif last.spread > profile.max_spread:
            regime = "HIGH_SPREAD"
            reason = f"Spread ({last.spread}) przekracza limit ({profile.max_spread})"
        elif len(candles) >= min_warmup:
            trend_sep = abs(ema_fast - ema_slow)
            min_sep = max(atr * self.min_sep_atr, 10 ** (-digits))

            if trend_sep < min_sep:
                regime = "RANGING"
                reason = "Brak wyraźnego trendu (EMA20 blisko EMA50)"
            else:
                adx_value = calc_adx(candles, self.adx_period) if self.min_adx > 0.0 else 0.0
                if self.min_adx > 0.0 and adx_value <= self.min_adx:
                    regime = "RANGING"
                    reason = f"Słaby trend (ADX {adx_value:.1f} <= {self.min_adx:.1f})"
                else:
                    direction: Literal["BUY", "SELL"] | None = None
                    if ema_fast > ema_slow and (
                        not self.use_ema50_slope or ema_slow_series[-1] > ema_slow_series[-6]
                    ):
                        regime = "TREND_UP"
                        direction = "BUY"
                    elif ema_fast < ema_slow and (
                        not self.use_ema50_slope or ema_slow_series[-1] < ema_slow_series[-6]
                    ):
                        regime = "TREND_DOWN"
                        direction = "SELL"
                    else:
                        regime = "RANGING"
                        reason = "Brak potwierdzenia nachylenia EMA50"

                    if direction is not None:
                        ema_trend = (
                            ema_series(closes, self.trend_period)[-1]
                            if self.use_ema200
                            else 0.0
                        )
                        signal, confidence, reason, entry, stop_loss, take_profit = (
                            self._evaluate_directional_setup(
                                direction=direction,
                                last=last,
                                profile=profile,
                                ema_fast=ema_fast,
                                ema_trend=ema_trend,
                                use_ema200=self.use_ema200,
                                atr=atr,
                                rsi=rsi,
                                trend_sep=trend_sep,
                                is_closed=is_closed,
                                has_open_position=has_open_position,
                                htf_bias=htf_bias,
                                rr_override=self.rr_override,
                                sl_atr_mult=effective_sl_atr_mult,
                            )
                        )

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
            risk_reward=effective_rr,
            signals_enabled=profile.signals_enabled,
            htf_bias=htf_bias,
            overlays={
                "ema_fast_point": {"time": last.time, "value": ema_fast},
                "ema_slow_point": {"time": last.time, "value": ema_slow},
                "price_lines": price_lines,
            },
        )
