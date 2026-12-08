import { StrategyEvaluation, TimeframeType } from "../types/market";
import {
  formatNumber,
  REGIME_LABELS,
  signalBadgeClass,
} from "../utils/format";

interface StrategyPanelProps {
  evaluation: StrategyEvaluation | null;
  timeframe: TimeframeType;
}

export function StrategyPanel({ evaluation, timeframe }: StrategyPanelProps) {
  if (!evaluation) {
    return <div className="empty-state">Oczekiwanie na dane strategii...</div>;
  }

  return (
    <>
      <div className="panel-head">
        <div>
          <h2>{evaluation.symbol}</h2>
          <span className="strategy-name">
            {evaluation.strategy} · {timeframe}
          </span>
        </div>
        <span
          className={`signal-badge large ${signalBadgeClass(evaluation.signal)}`}
        >
          {evaluation.signal}
        </span>
      </div>

      <div className="reason-box">
        <div className="regime-row">
          <span>Reżim:</span>
          <strong>{REGIME_LABELS[evaluation.regime]}</strong>
        </div>
        <p>{evaluation.reason}</p>
      </div>

      <div className="levels-grid">
        <div className="level-card level-entry">
          <span>Entry</span>
          <strong>{formatNumber(evaluation.entry)}</strong>
        </div>
        <div className="level-card level-sl">
          <span>Stop Loss</span>
          <strong>{formatNumber(evaluation.stop_loss)}</strong>
        </div>
        <div className="level-card level-tp">
          <span>Take Profit</span>
          <strong>{formatNumber(evaluation.take_profit)}</strong>
        </div>
        <div className="level-card">
          <span>Risk / Reward</span>
          <strong>1 : {evaluation.risk_reward}</strong>
        </div>
      </div>

      <div className="metrics-list">
        <div className="metric-row">
          <span>Cena</span>
          <strong>{formatNumber(evaluation.price)}</strong>
        </div>
        <div className="metric-row">
          <span>Spread (limit {evaluation.max_spread})</span>
          <strong
            className={
              evaluation.spread > evaluation.max_spread ? "text-danger" : ""
            }
          >
            {formatNumber(evaluation.spread)}
          </strong>
        </div>
        <div className="metric-row">
          <span>EMA 20 / EMA 50</span>
          <strong>
            {formatNumber(evaluation.ema_fast)} /{" "}
            {formatNumber(evaluation.ema_slow)}
          </strong>
        </div>
        <div className="metric-row">
          <span>ATR (14)</span>
          <strong>{formatNumber(evaluation.atr)}</strong>
        </div>
        <div className="metric-row">
          <span>RSI (14)</span>
          <strong>{formatNumber(evaluation.rsi)}</strong>
        </div>
        <div className="metric-row">
          <span>Pewność sygnału</span>
          <strong>{Math.round(evaluation.confidence * 100)}%</strong>
        </div>
      </div>
    </>
  );
}
