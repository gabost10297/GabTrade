import { FeedMode, TimeframeType } from "../types/market";
import { TIMEFRAMES } from "../utils/format";

interface TopBarProps {
  version: string;
  feedMode: FeedMode;
  timeframe: TimeframeType;
  isSwitching: boolean;
  backendUrl: string;
  wsStatus: string;
  onConfigChange: (nextFeed: FeedMode, nextTf: TimeframeType) => void;
}

export function TopBar({
  version,
  feedMode,
  timeframe,
  isSwitching,
  backendUrl,
  wsStatus,
  onConfigChange,
}: TopBarProps) {
  return (
    <header className="topbar">
      <div className="brand">
        <h1>GabTrade</h1>
        <span className="version-tag">
          v{version} · {feedMode} · {timeframe}
        </span>
      </div>

      <div className="topbar-controls">
        <div className="segmented-group" role="group" aria-label="Źródło danych">
          <button
            type="button"
            className={`seg-btn ${feedMode === "binance" ? "active" : ""}`}
            disabled={isSwitching}
            onClick={() => onConfigChange("binance", timeframe)}
          >
            Binance Live
          </button>
          <button
            type="button"
            className={`seg-btn ${feedMode === "replay" ? "active" : ""}`}
            disabled={isSwitching}
            onClick={() => onConfigChange("replay", timeframe)}
          >
            Replay
          </button>
        </div>

        <div className="segmented-group" role="group" aria-label="Interwał">
          {TIMEFRAMES.map((tf) => (
            <button
              key={tf}
              type="button"
              className={`seg-btn ${timeframe === tf ? "active" : ""}`}
              disabled={isSwitching}
              onClick={() => onConfigChange(feedMode, tf)}
            >
              {tf}
            </button>
          ))}
        </div>

        {isSwitching && <span className="switching-tag">Ładowanie...</span>}
      </div>

      <div className="connection-meta">
        <span className="meta-url">{backendUrl || "..."}</span>
        <span
          className={`status-pill ${
            wsStatus.includes("Live") ? "status-ok" : "status-warn"
          }`}
        >
          {wsStatus}
        </span>
      </div>
    </header>
  );
}
