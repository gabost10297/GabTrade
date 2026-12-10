export type SignalType = "BUY" | "SELL" | "WAIT";
export type HtfBias = "UP" | "DOWN" | "NEUTRAL";
export type RegimeType =
  | "TREND_UP"
  | "TREND_DOWN"
  | "RANGING"
  | "HIGH_SPREAD"
  | "OUT_OF_SESSION";
export type SignalOutcome = "OPEN" | "WIN" | "LOSS" | "BE" | "EOD_CLOSE";
export type FeedMode = "binance" | "replay";
export type TimeframeType = "M5" | "M15" | "H1";

export interface BackendConfig {
  url: string;
  token: string;
}

export interface EmailAlertStatus {
  enabled: boolean;
  configured: boolean;
  sent_today: number;
  max_per_day: number;
}

export interface EmailTestFeedback {
  ok: boolean;
  message: string;
}

export interface HealthResponse {
  status: string;
  version: string;
  packaged: boolean;
  markets: string[];
  feed?: FeedMode;
  timeframe?: TimeframeType;
}

export interface CandleData {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  spread: number;
  is_closed?: boolean;
}

export interface LinePoint {
  time: number;
  value: number;
}

export interface PriceLineOverlay {
  id: string;
  title: string;
  price: number;
  color: string;
  style: "solid" | "dashed";
}

export interface StrategyEvaluation {
  symbol: string;
  strategy: string;
  time: number;
  signal: SignalType;
  regime: RegimeType;
  confidence: number;
  reason: string;
  price: number;
  spread: number;
  max_spread: number;
  atr: number;
  ema_fast: number;
  ema_slow: number;
  rsi: number;
  entry: number | null;
  stop_loss: number | null;
  take_profit: number | null;
  risk_reward: number;
  signals_enabled?: boolean;
  htf_bias?: HtfBias | null;
  profile_id?: string | null;
  profile_label?: string | null;
  eod_close_utc?: string | null;
  overlays: {
    ema_fast_point: LinePoint;
    ema_slow_point: LinePoint;
    price_lines: PriceLineOverlay[];
  };
}

export interface MarketSnapshot {
  symbol: string;
  feed?: FeedMode;
  timeframe?: TimeframeType;
  signals_enabled?: boolean;
  htf_bias?: HtfBias | null;
  candles: CandleData[];
  indicators: {
    ema_fast: LinePoint[];
    ema_slow: LinePoint[];
  };
  evaluation: StrategyEvaluation | null;
}

export interface MarketUpdateEvent {
  symbol: string;
  signals_enabled?: boolean;
  htf_bias?: HtfBias | null;
  candle: CandleData;
  evaluation: StrategyEvaluation;
}

export interface SignalNotificationPayload {
  symbol: string;
  side: "BUY" | "SELL";
  profileId?: string;
  slPct?: number;
  tpPct?: number;
  entry: number;
}

export interface SignalLogEntry {
  id: string;
  time: number;
  symbol: string;
  strategy: string;
  signal: "BUY" | "SELL";
  entry: number;
  stop_loss: number;
  take_profit: number;
  risk_reward: number;
  confidence: number;
  reason: string;
  profile_id?: string | null;
  profile_label?: string | null;
  eod_close_utc?: string | null;
  sl_pct?: number;
  tp_pct?: number;
  outcome: SignalOutcome;
  is_breakeven?: boolean;
  exit_price: number | null;
  resolved_time: number | null;
  pnl_points: number | null;
  pnl_r: number | null;
}

export type WsServerMessage =
  | {
      type: "welcome";
      version: string;
      markets: string[];
      feed?: FeedMode;
      timeframe?: TimeframeType;
    }
  | {
      type: "config_updated";
      feed?: FeedMode;
      timeframe?: TimeframeType;
    }
  | {
      type: "overview";
      feed?: FeedMode;
      timeframe?: TimeframeType;
      markets: Record<string, StrategyEvaluation>;
    }
  | ({
      type: "snapshot";
    } & MarketSnapshot)
  | {
      type: "market_update";
      symbol: string;
      feed?: FeedMode;
      timeframe?: TimeframeType;
      signals_enabled?: boolean;
      htf_bias?: HtfBias | null;
      candle: CandleData;
      evaluation: StrategyEvaluation;
    }
  | {
      type: "signal_log";
      signals: SignalLogEntry[];
    }
  | {
      type: "signal_event";
      signal: SignalLogEntry;
    }
  | {
      type: "pong";
    };
