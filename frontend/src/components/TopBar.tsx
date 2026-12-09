import {
  EmailAlertStatus,
  EmailTestFeedback,
  FeedMode,
  TimeframeType,
} from "../types/market";
import { TIMEFRAMES } from "../utils/format";

interface TopBarProps {
  version: string;
  feedMode: FeedMode;
  timeframe: TimeframeType;
  isSwitching: boolean;
  alertsEnabled: boolean;
  emailStatus: EmailAlertStatus | null;
  isSendingTestEmail: boolean;
  emailTestFeedback: EmailTestFeedback | null;
  backendUrl: string;
  wsStatus: string;
  onConfigChange: (nextFeed: FeedMode, nextTf: TimeframeType) => void;
  onToggleAlerts: () => void;
  onSendTestEmail: () => void;
}

function formatEmailBadgeLabel(
  emailStatus: EmailAlertStatus | null,
  isSending: boolean
): string {
  if (isSending) return "Email...";
  if (!emailStatus) return "Email";
  if (!emailStatus.enabled) return "Email: OFF";
  if (!emailStatus.configured) return "Email: Brak SMTP";
  return `Email: ON (${emailStatus.sent_today}/${emailStatus.max_per_day})`;
}

export function TopBar({
  version,
  feedMode,
  timeframe,
  isSwitching,
  alertsEnabled,
  emailStatus,
  isSendingTestEmail,
  emailTestFeedback,
  backendUrl,
  wsStatus,
  onConfigChange,
  onToggleAlerts,
  onSendTestEmail,
}: TopBarProps) {
  const emailReady = Boolean(emailStatus?.enabled && emailStatus?.configured);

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

        <button
          type="button"
          className={`alert-toggle-btn ${alertsEnabled ? "is-on" : "is-muted"}`}
          aria-pressed={alertsEnabled}
          onClick={onToggleAlerts}
          title={
            alertsEnabled
              ? "Wycisz alerty dźwiękowe i powiadomienia desktopowe"
              : "Włącz alerty dźwiękowe i powiadomienia desktopowe"
          }
        >
          {alertsEnabled ? "🔔 Alerty ON" : "🔕 Wyciszono"}
        </button>

        <div className="email-test-group">
          <button
            type="button"
            className={`email-test-btn ${emailReady ? "is-ready" : "is-off"}`}
            disabled={!backendUrl || isSendingTestEmail}
            onClick={onSendTestEmail}
            title="Wyślij testowy alert e-mail (SMTP)"
          >
            {formatEmailBadgeLabel(emailStatus, isSendingTestEmail)}
          </button>
          {emailTestFeedback && (
            <span
              className={`email-feedback ${
                emailTestFeedback.ok ? "is-ok" : "is-err"
              }`}
              role="status"
            >
              {emailTestFeedback.message}
            </span>
          )}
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
