from collections.abc import Sequence

from engine.models import Candle


def ema_series(values: Sequence[float], period: int) -> list[float]:
    if not values:
        return []
    alpha = 2.0 / (period + 1)
    ema = values[0]
    result = [ema]
    for price in values[1:]:
        ema = (price - ema) * alpha + ema
        result.append(ema)
    return result


def atr(candles: Sequence[Candle], period: int) -> float:
    if len(candles) < 2:
        return max(candles[-1].high - candles[-1].low, 1e-6) if candles else 0.0

    true_ranges: list[float] = []
    for i in range(1, len(candles)):
        curr = candles[i]
        prev_close = candles[i - 1].close
        tr = max(
            curr.high - curr.low,
            abs(curr.high - prev_close),
            abs(curr.low - prev_close),
        )
        true_ranges.append(tr)

    window = true_ranges[-period:]
    return sum(window) / len(window)


def rsi(closes: Sequence[float], period: int) -> float:
    if len(closes) <= period:
        return 50.0

    gains = 0.0
    losses = 0.0
    start = len(closes) - period
    for i in range(start, len(closes)):
        diff = closes[i] - closes[i - 1]
        if diff >= 0:
            gains += diff
        else:
            losses += -diff

    avg_gain = gains / period
    avg_loss = losses / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))
