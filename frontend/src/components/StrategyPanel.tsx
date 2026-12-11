import { StrategyEvaluation, TimeframeType } from "../types/market";
import {
  formatNumber,
  REGIME_LABELS,
  signalBadgeClass,
} from "../utils/format";

interface StrategyPanelProps {
  evaluation: StrategyEvaluation | null;
  timeframe: TimeframeType;
  chartTimeframe?: TimeframeType;
  profileRiskRewards?: number[];
}

function formatRiskRewardList(values: number[]): string {
  return values.map((rr) => `1 : ${rr}`).join(" / ");
}

export function StrategyPanel({
  evaluation,
  timeframe,
  chartTimeframe,
  profileRiskRewards,
}: StrategyPanelProps) {
  if (!evaluation) {
    return <div className="empty-state">Oczekiwanie na dane strategii...</div>;
  }

  const isPreview = evaluation.signals_enabled === false;
  const isDifferentChartTf =
    chartTimeframe !== undefined && chartTimeframe !== timeframe;
  const hasLevels =
    evaluation.entry !== null &&
    evaluation.stop_loss !== null &&
    evaluation.take_profit !== null &&
    evaluation.entry > 0;

  const slPct = hasLevels
    ? (Math.abs(evaluation.entry! - evaluation.stop_loss!) / evaluation.entry!) *
      100
    : null;
  const tpPct = hasLevels
    ? (Math.abs(evaluation.take_profit! - evaluation.entry!) / evaluation.entry!) *
      100
    : null;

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

      {isDifferentChartTf && (
        <div className="chart-tf-notice" role="status">
          Podgląd wykresu: <strong>{chartTimeframe}</strong> · Silnik sygnałowy pracuje na{" "}
          <strong>{timeframe}</strong>
        </div>
      )}

      {isPreview && (
        <div className="preview-notice" role="status">
          Tryb podglądu — sygnały wyłączone (oczekuje na osobną strategię)
        </div>
      )}

      <div className="reason-box">
        <div className="regime-row">
          <div className="regime-info">
            <span>Reżim:</span>
            <strong>{REGIME_LABELS[evaluation.regime]}</strong>
          </div>
          {evaluation.htf_bias && (
            <span
              className={`htf-badge htf-${evaluation.htf_bias.toLowerCase()}`}
              title="Filtr kierunku z zamkniętych świec H1"
            >
              H1 Bias: {evaluation.htf_bias}
            </span>
          )}
        </div>
        <p>{evaluation.reason}</p>
      </div>

      {slPct !== null && tpPct !== null && (
        <div className="xstation-pct-bar" title="Dystanse procentowe pod kalkulator xStation">
          <span className="pct-sl">
            SL {slPct > 0 ? `-${slPct.toFixed(2)}%` : "0.00%"}
          </span>
          <span className="pct-sep">|</span>
          <span className="pct-tp">TP +{tpPct.toFixed(2)}%</span>
        </div>
      )}

      <div className="levels-grid">
        <div className="level-card level-entry">
          <span>Entry</span>
          <strong>{formatNumber(evaluation.entry)}</strong>
        </div>
        <div className="level-card level-sl">
          <div className="level-label-row">
            <span>Stop Loss</span>
            {slPct !== null && (
              <small className="level-pct">
                {slPct > 0 ? `-${slPct.toFixed(2)}%` : "0.00%"}
              </small>
            )}
          </div>
          <strong>{formatNumber(evaluation.stop_loss)}</strong>
        </div>
        <div className="level-card level-tp">
          <div className="level-label-row">
            <span>Take Profit</span>
            {tpPct !== null && (
              <small className="level-pct">+{tpPct.toFixed(2)}%</small>
            )}
          </div>
          <strong>{formatNumber(evaluation.take_profit)}</strong>
        </div>
        <div className="level-card">
          <span>Risk / Reward</span>
          <strong>
            {(() => {
              const activeRrs = evaluation.active_risk_rewards;
              if (activeRrs && activeRrs.length > 0) {
                return formatRiskRewardList(activeRrs);
              }
              if (evaluation.signal === "BUY" || evaluation.signal === "SELL") {
                return `1 : ${evaluation.risk_reward}`;
              }
              const configuredRrs =
                evaluation.profile_risk_rewards &&
                evaluation.profile_risk_rewards.length > 0
                  ? evaluation.profile_risk_rewards
                  : profileRiskRewards && profileRiskRewards.length > 0
                    ? profileRiskRewards
                    : [evaluation.risk_reward];
              return formatRiskRewardList(configuredRrs);
            })()}
          </strong>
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
