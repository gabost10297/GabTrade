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


def adx(candles: Sequence[Candle], period: int = 14) -> float:
    """Oblicza bieżącą wartość wskaźnika ADX metodą wygładzania Wildera."""
    if period <= 0:
        raise ValueError("Okres ADX musi być dodatni")
    if len(candles) < (2 * period):
        return 0.0

    tr_list: list[float] = []
    plus_dm_list: list[float] = []
    minus_dm_list: list[float] = []

    for i in range(1, len(candles)):
        curr = candles[i]
        prev = candles[i - 1]
        tr = max(
            curr.high - curr.low,
            abs(curr.high - prev.close),
            abs(curr.low - prev.close),
        )
        up_move = curr.high - prev.high
        down_move = prev.low - curr.low
        plus_dm = up_move if (up_move > down_move and up_move > 0.0) else 0.0
        minus_dm = down_move if (down_move > up_move and down_move > 0.0) else 0.0

        tr_list.append(tr)
        plus_dm_list.append(plus_dm)
        minus_dm_list.append(minus_dm)

    def _calc_dx(tr_val: float, plus_val: float, minus_val: float) -> float:
        if tr_val <= 0.0:
            return 0.0
        plus_di = 100.0 * (plus_val / tr_val)
        minus_di = 100.0 * (minus_val / tr_val)
        di_sum = plus_di + minus_di
        if di_sum <= 0.0:
            return 0.0
        return 100.0 * abs(plus_di - minus_di) / di_sum

    smoothed_tr = sum(tr_list[:period])
    smoothed_plus_dm = sum(plus_dm_list[:period])
    smoothed_minus_dm = sum(minus_dm_list[:period])
    dx_values: list[float] = [_calc_dx(smoothed_tr, smoothed_plus_dm, smoothed_minus_dm)]

    for i in range(period, len(tr_list)):
        smoothed_tr = smoothed_tr - (smoothed_tr / period) + tr_list[i]
        smoothed_plus_dm = smoothed_plus_dm - (smoothed_plus_dm / period) + plus_dm_list[i]
        smoothed_minus_dm = smoothed_minus_dm - (smoothed_minus_dm / period) + minus_dm_list[i]
        dx_values.append(_calc_dx(smoothed_tr, smoothed_plus_dm, smoothed_minus_dm))

    adx_val = sum(dx_values[:period]) / period
    for dx in dx_values[period:]:
        adx_val = ((adx_val * (period - 1)) + dx) / period

    return adx_val
