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
  latestPrices: Record<string, number>;
  onSelectMarket: (symbol: string) => void;
}

function getSlTpPcts(item: SignalLogEntry): { slPct: number; tpPct: number } {
  const slPct =
    item.sl_pct ??
    (item.entry > 0
      ? (Math.abs(item.entry - item.stop_loss) / item.entry) * 100
      : 0);
  const tpPct =
    item.tp_pct ??
    (item.entry > 0
      ? (Math.abs(item.take_profit - item.entry) / item.entry) * 100
      : 0);
  return { slPct, tpPct };
}

function computeLiveOpenPnl(
  item: SignalLogEntry,
  currentPrice: number | undefined
): { pnlR: number; pnlPct: number } | null {
  if (item.outcome !== "OPEN" || currentPrice === undefined || item.entry <= 0) {
    return null;
  }
  const sign = item.signal === "BUY" ? 1 : -1;
  const pnlPoints = (currentPrice - item.entry) * sign;
  const pnlPct = (pnlPoints / item.entry) * 100;

  const slDist = Math.abs(item.entry - item.stop_loss);
  const riskPoints =
    slDist > 1e-9
      ? slDist
      : item.sl_pct && item.sl_pct > 0
        ? item.entry * (item.sl_pct / 100)
        : item.risk_reward > 0
          ? Math.abs(item.take_profit - item.entry) / item.risk_reward
          : 0;

  const pnlR = riskPoints > 0 ? pnlPoints / riskPoints : 0;
  return { pnlR, pnlPct };
}

export function SignalLogPanel({
  signalLog,
  activeSymbol,
  latestPrices,
  onSelectMarket,
}: SignalLogPanelProps) {
  const { winsCount, lossesCount, beCount, winRate, totalR } = useMemo(() => {
    const resolved = signalLog.filter((item) => item.outcome !== "OPEN");
    const wins = resolved.filter(
      (item) =>
        item.outcome === "WIN" ||
        (item.outcome === "EOD_CLOSE" && (item.pnl_r ?? 0) > 0)
    ).length;
    const losses = resolved.filter(
      (item) =>
        item.outcome === "LOSS" ||
        (item.outcome === "EOD_CLOSE" && (item.pnl_r ?? 0) < 0)
    ).length;
    const be = resolved.filter(
      (item) =>
        item.outcome === "BE" ||
        (item.outcome === "EOD_CLOSE" && (item.pnl_r ?? 0) === 0)
    ).length;
    const sumR = resolved.reduce((acc, item) => acc + (item.pnl_r ?? 0), 0);
    return {
      winsCount: wins,
      lossesCount: losses,
      beCount: be,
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
              WR {winRate}% ({winsCount}W/{beCount > 0 ? `${beCount}BE/` : ""}{lossesCount}L)
            </span>
          )}
          <span className="log-count">{signalLog.length}</span>
        </div>
      </div>

      {signalLog.length === 0 ? (
        <div className="empty-state">Brak sygnałów BUY / SELL</div>
      ) : (
        <div className="signal-log-list">
          {signalLog.map((item) => {
            const { slPct, tpPct } = getSlTpPcts(item);
            const livePnl = computeLiveOpenPnl(item, latestPrices[item.symbol]);

            return (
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
                  {item.profile_id && (
                    <span
                      className={`profile-badge ${
                        item.profile_id === "A-INTRADAY"
                          ? "profile-intraday"
                          : "profile-swing"
                      }`}
                      title={item.profile_label ?? item.profile_id}
                    >
                      {item.profile_id}
                    </span>
                  )}
                  <span
                    className={`signal-badge ${signalBadgeClass(item.signal)}`}
                  >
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

                <div className="signal-log-pcts">
                  <span className="pct-sl">SL -{slPct.toFixed(2)}%</span>
                  {" "}
                  <span className="pct-sep" aria-hidden="true">|</span>
                  {" "}
                  <span className="pct-tp">TP +{tpPct.toFixed(2)}%</span>
                </div>

                <div className="signal-log-outcome">
                  <span
                    className={`outcome-badge ${outcomeBadgeClass(item.outcome)}`}
                  >
                    {outcomeLabel(item)}
                  </span>
                  {item.outcome === "OPEN" ? (
                    livePnl !== null ? (
                      <span
                        className={`outcome-pnl ${
                          livePnl.pnlR >= 0 ? "pnl-positive" : "pnl-negative"
                        }`}
                      >
                        {formatSigned(livePnl.pnlR, 2)}R (
                        {formatSigned(livePnl.pnlPct, 2)}%)
                      </span>
                    ) : (
                      <span className="outcome-pnl">
                        {item.is_breakeven
                          ? "SL na BE — czeka na TP"
                          : item.eod_close_utc
                            ? `Czeka na SL/TP (EOD ${item.eod_close_utc})`
                            : "Czeka na SL/TP"}
                      </span>
                    )
                  ) : (
                    <span className="outcome-pnl">
                      {item.outcome === "BE"
                        ? "Zamknięto na BE (+0.00 pkt)"
                        : `${formatSigned(item.pnl_points)} pkt`}
                    </span>
                  )}
                </div>
              </button>
            );
          })}
        </div>
      )}
    </section>
  );
}
