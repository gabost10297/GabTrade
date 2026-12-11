import { MarketChart } from "./components/MarketChart";
import { MarketTabs } from "./components/MarketTabs";
import { SignalLogPanel } from "./components/SignalLogPanel";
import { StrategyPanel } from "./components/StrategyPanel";
import { TopBar } from "./components/TopBar";
import { useMarketStream } from "./hooks/useMarketStream";
import { StrategyEvaluation } from "./types/market";
import "./App.css";

export function App() {
  const {
    backendUrl,
    health,
    wsStatus,
    error,
    strategyTimeframe,
    chartTimeframe,
    isChartLoading,
    alertsEnabled,
    emailStatus,
    isSendingTestEmail,
    emailTestFeedback,
    markets,
    activeSymbol,
    overview,
    snapshot,
    liveUpdate,
    signalLog,
    selectMarket,
    selectChartTimeframe,
    toggleAlerts,
    sendTestEmail,
  } = useMarketStream();

  const activeEval: StrategyEvaluation | null =
    liveUpdate?.symbol === activeSymbol
      ? liveUpdate.evaluation
      : overview[activeSymbol] ?? snapshot?.evaluation ?? null;

  const latestPrices: Record<string, number> = {};
  for (const [sym, ev] of Object.entries(overview)) {
    latestPrices[sym] = ev.price;
  }
  if (snapshot?.evaluation && (snapshot.timeframe ?? strategyTimeframe) === strategyTimeframe) {
    const lastCandle = snapshot.candles[snapshot.candles.length - 1];
    latestPrices[snapshot.symbol] =
      lastCandle?.close ?? snapshot.evaluation.price;
  }
  if (liveUpdate) {
    latestPrices[liveUpdate.symbol] = liveUpdate.candle.close;
  }

  return (
    <div className="app-shell">
      <TopBar
        version={health?.version ?? "0.3.4"}
        strategyTimeframe={strategyTimeframe}
        chartTimeframe={chartTimeframe}
        alertsEnabled={alertsEnabled}
        emailStatus={emailStatus}
        isSendingTestEmail={isSendingTestEmail}
        emailTestFeedback={emailTestFeedback}
        backendUrl={backendUrl}
        wsStatus={wsStatus}
        onChartTimeframeChange={selectChartTimeframe}
        onToggleAlerts={toggleAlerts}
        onSendTestEmail={sendTestEmail}
      />

      {error && <div className="error-banner">Błąd połączenia: {error}</div>}

      <MarketTabs
        markets={markets}
        activeSymbol={activeSymbol}
        overview={overview}
        onSelectMarket={selectMarket}
      />

      <main className="workspace">
        <section className="chart-panel">
          <MarketChart
            snapshot={snapshot}
            liveUpdate={liveUpdate}
            chartTimeframe={chartTimeframe}
            strategyTimeframe={strategyTimeframe}
            isChartLoading={isChartLoading}
            livePriceLines={activeEval?.overlays.price_lines}
          />
        </section>

        <aside className="strategy-panel">
          <StrategyPanel
            evaluation={activeEval}
            timeframe={strategyTimeframe}
            chartTimeframe={chartTimeframe}
            profileRiskRewards={snapshot?.profile_risk_rewards}
          />
          <SignalLogPanel
            signalLog={signalLog}
            activeSymbol={activeSymbol}
            latestPrices={latestPrices}
            onSelectMarket={selectMarket}
          />
        </aside>
      </main>
    </div>
  );
}

export default App;
