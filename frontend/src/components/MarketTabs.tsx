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
        const isPreview = item?.signals_enabled === false;
        return (
          <button
            key={sym}
            type="button"
            className={`market-tab ${isActive ? "active" : ""} ${
              isPreview ? "is-preview" : ""
            }`}
            onClick={() => onSelectMarket(sym)}
          >
            <div className="tab-header">
              <div className="tab-title-group">
                <span className="tab-symbol">{sym}</span>
                {isPreview && <span className="preview-badge">PODGLĄD</span>}
              </div>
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
