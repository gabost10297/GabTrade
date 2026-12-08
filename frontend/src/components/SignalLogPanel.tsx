import { useMemo } from "react";
import { SignalLogEntry } from "../types/market";
import {
  formatNumber,
  formatSignalTime,
  formatSigned,
  outcomeBadgeClass,
  outcomeLabel,
  signalBadgeClass,
} from "../utils/format";

interface SignalLogPanelProps {
  signalLog: SignalLogEntry[];
  activeSymbol: string;
  onSelectMarket: (symbol: string) => void;
}

export function SignalLogPanel({
  signalLog,
  activeSymbol,
  onSelectMarket,
}: SignalLogPanelProps) {
  const { winsCount, lossesCount, winRate, totalR } = useMemo(() => {
    const resolved = signalLog.filter((item) => item.outcome !== "OPEN");
    const wins = resolved.filter((item) => item.outcome === "WIN").length;
    const losses = resolved.length - wins;
    const sumR = resolved.reduce((acc, item) => acc + (item.pnl_r ?? 0), 0);
    return {
      winsCount: wins,
      lossesCount: losses,
      winRate:
        resolved.length > 0 ? Math.round((wins / resolved.length) * 100) : null,
      totalR: resolved.length > 0 ? sumR : null,
    };
  }, [signalLog]);

  return (
    <section className="signal-log" aria-label="Dziennik sygnałów">
      <div className="signal-log-header">
        <h3>Dziennik sygnałów</h3>
        <div className="signal-log-stats">
          {totalR !== null && (
            <span
              className={`total-r-pill ${
                totalR >= 0 ? "outcome-win" : "outcome-loss"
              }`}
              title="Łączny wynik zamkniętych sygnałów w jednostkach ryzyka R"
            >
              {formatSigned(totalR, 1)}R
            </span>
          )}
          {winRate !== null && (
            <span
              className="winrate-pill"
              title="Skuteczność zamkniętych sygnałów"
            >
              WR {winRate}% ({winsCount}W/{lossesCount}L)
            </span>
          )}
          <span className="log-count">{signalLog.length}</span>
        </div>
      </div>

      {signalLog.length === 0 ? (
        <div className="empty-state">Brak sygnałów BUY / SELL</div>
      ) : (
        <div className="signal-log-list">
          {signalLog.map((item) => (
            <button
              key={item.id}
              type="button"
              className={`signal-log-item ${
                item.symbol === activeSymbol ? "is-active-symbol" : ""
              }`}
              onClick={() => onSelectMarket(item.symbol)}
              title={item.reason}
            >
              <div className="signal-log-top">
                <span className="signal-log-symbol">{item.symbol}</span>
                <span className={`signal-badge ${signalBadgeClass(item.signal)}`}>
                  {item.signal}
                </span>
                <span className="signal-log-time">
                  {formatSignalTime(item.time)}
                </span>
              </div>

              <div className="signal-log-levels">
                <span className="lvl-entry">E: {formatNumber(item.entry)}</span>
                <span className="lvl-sl">
                  SL: {formatNumber(item.stop_loss)}
                </span>
                <span className="lvl-tp">
                  TP: {formatNumber(item.take_profit)}
                </span>
              </div>

              <div className="signal-log-outcome">
                <span
                  className={`outcome-badge ${outcomeBadgeClass(item.outcome)}`}
                >
                  {outcomeLabel(item)}
                </span>
                <span className="outcome-pnl">
                  {item.outcome === "OPEN"
                    ? "Czeka na SL/TP"
                    : `${formatSigned(item.pnl_points)} pkt`}
                </span>
              </div>
            </button>
          ))}
        </div>
      )}
    </section>
  );
}
