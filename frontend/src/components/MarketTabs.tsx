import { StrategyEvaluation } from "../types/market";
import {
  formatNumber,
  REGIME_LABELS,
  signalBadgeClass,
} from "../utils/format";

interface MarketTabsProps {
  markets: string[];
  activeSymbol: string;
  overview: Record<string, StrategyEvaluation>;
  onSelectMarket: (symbol: string) => void;
}

export function MarketTabs({
  markets,
  activeSymbol,
  overview,
  onSelectMarket,
}: MarketTabsProps) {
  return (
    <section className="market-tabs" aria-label="Rynki">
      {markets.map((sym) => {
        const item = overview[sym];
        const isActive = sym === activeSymbol;
        return (
          <button
            key={sym}
            type="button"
            className={`market-tab ${isActive ? "active" : ""}`}
            onClick={() => onSelectMarket(sym)}
          >
            <div className="tab-header">
              <span className="tab-symbol">{sym}</span>
              <span
                className={`signal-badge ${signalBadgeClass(
                  item?.signal ?? "WAIT"
                )}`}
              >
                {item?.signal ?? "WAIT"}
              </span>
            </div>
            <div className="tab-price">
              {item ? formatNumber(item.price) : "—"}
            </div>
            <div className="tab-sub">
              {item ? REGIME_LABELS[item.regime] : "Ładowanie..."}
            </div>
          </button>
        );
      })}
    </section>
  );
}
