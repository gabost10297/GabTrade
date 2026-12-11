from dataclasses import asdict, dataclass, field
from typing import Any, Literal

SignalType = Literal["BUY", "SELL", "WAIT"]
RegimeType = Literal["TREND_UP", "TREND_DOWN", "RANGING", "HIGH_SPREAD", "OUT_OF_SESSION"]
OutcomeType = Literal["OPEN", "WIN", "LOSS", "BE", "EOD_CLOSE"]
TimeframeType = Literal["M5", "M15", "H1"]
BinanceMarketType = Literal["spot", "futures"]


@dataclass(slots=True)
class MarketProfile:
    symbol: str
    atr_sl_multiplier: float = 1.5
    sl_atr_mult: float = 1.5
    risk_reward: float = 2.0
    max_spread: float = 5.0
    digits: int = 2
    timezone: str = "UTC"
    binance_symbol: str = ""
    binance_market: BinanceMarketType = "spot"
    session_start: str | None = None
    session_end: str | None = None
    session_weekdays: tuple[int, ...] = (0, 1, 2, 3, 4, 5, 6)
    signals_enabled: bool = True
    htf_filter: str = "off"
    profile_id: str | None = None
    profile_label: str | None = None
    eod_close_utc: str | None = None
    profiles: tuple["MarketProfile", ...] = ()

    def __post_init__(self) -> None:
        if self.sl_atr_mult == 1.5 and self.atr_sl_multiplier != 1.5:
            self.sl_atr_mult = self.atr_sl_multiplier
        elif self.atr_sl_multiplier == 1.5 and self.sl_atr_mult != 1.5:
            self.atr_sl_multiplier = self.sl_atr_mult

    def signal_profiles(self) -> tuple["MarketProfile", ...]:
        """Zwraca listę profili sygnałowych (lub pojedynczy profil bazowy)."""
        return self.profiles if self.profiles else (self,)


@dataclass(slots=True)
class Candle:
    time: int  # Unix timestamp w sekundach (wymagany przez Lightweight Charts)
    open: float
    high: float
    low: float
    close: float
    volume: float
    spread: float
    is_closed: bool = True

    def to_chart_dict(self) -> dict[str, float | int | bool]:
        return {
            "time": self.time,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
            "spread": self.spread,
            "is_closed": self.is_closed,
        }


@dataclass(slots=True)
class StrategyEvaluation:
    symbol: str
    strategy: str
    time: int
    signal: SignalType
    regime: RegimeType
    confidence: float
    reason: str
    price: float
    spread: float
    max_spread: float
    atr: float
    ema_fast: float
    ema_slow: float
    rsi: float
    entry: float | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    risk_reward: float = 2.0
    profile_risk_rewards: list[float] = field(default_factory=list)
    active_risk_rewards: list[float] = field(default_factory=list)
    signals_enabled: bool = True
    htf_bias: str | None = None
    profile_id: str | None = None
    profile_label: str | None = None
    eod_close_utc: str | None = None
    overlays: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class SignalLogEntry:
    id: str
    time: int
    symbol: str
    strategy: str
    signal: Literal["BUY", "SELL"]
    entry: float
    stop_loss: float
    take_profit: float
    risk_reward: float
    confidence: float
    reason: str
    profile_id: str | None = None
    profile_label: str | None = None
    eod_close_utc: str | None = None
    sl_pct: float = 0.0
    tp_pct: float = 0.0
    outcome: OutcomeType = "OPEN"
    is_breakeven: bool = False
    exit_price: float | None = None
    resolved_time: int | None = None
    closed_at: int | None = None
    duration_hours: float | None = None
    overnight_nights: int = 0
    is_time_exit: bool = False
    pnl_points: float | None = None
    pnl_r: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_price_lines(
    entry: float,
    stop_loss: float,
    take_profit: float,
    entry_title: str,
    sl_title: str = "SL",
) -> list[dict[str, Any]]:
    """Buduje jednolitą definicję linii poziomów cenowych (Entry, SL, TP) dla wykresu."""
    return [
        {
            "id": "entry",
            "title": entry_title,
            "price": entry,
            "color": "#38bdf8",
            "style": "solid",
        },
        {
            "id": "sl",
            "title": sl_title,
            "price": stop_loss,
            "color": "#ef4444",
            "style": "dashed",
        },
        {
            "id": "tp",
            "title": "TP",
            "price": take_profit,
            "color": "#22c55e",
            "style": "dashed",
        },
    ]
