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
    feedMode,
    timeframe,
    isSwitching,
    markets,
    activeSymbol,
    overview,
    snapshot,
    liveUpdate,
    signalLog,
    selectMarket,
    updateConfig,
  } = useMarketStream();

  const activeEval: StrategyEvaluation | null =
    liveUpdate?.symbol === activeSymbol
      ? liveUpdate.evaluation
      : overview[activeSymbol] ?? snapshot?.evaluation ?? null;

  return (
    <div className="app-shell">
      <TopBar
        version={health?.version ?? "0.2.0"}
        feedMode={feedMode}
        timeframe={timeframe}
        isSwitching={isSwitching}
        backendUrl={backendUrl}
        wsStatus={wsStatus}
        onConfigChange={updateConfig}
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
          <MarketChart snapshot={snapshot} liveUpdate={liveUpdate} />
        </section>

        <aside className="strategy-panel">
          <StrategyPanel evaluation={activeEval} timeframe={timeframe} />
          <SignalLogPanel
            signalLog={signalLog}
            activeSymbol={activeSymbol}
            onSelectMarket={selectMarket}
          />
        </aside>
      </main>
    </div>
  );
}

export default App;
