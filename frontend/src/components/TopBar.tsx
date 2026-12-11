import {
  EmailAlertStatus,
  EmailTestFeedback,
  TimeframeType,
} from "../types/market";
import { TIMEFRAMES } from "../utils/format";

interface TopBarProps {
  version: string;
  strategyTimeframe: TimeframeType;
  chartTimeframe: TimeframeType;
  alertsEnabled: boolean;
  emailStatus: EmailAlertStatus | null;
  isSendingTestEmail: boolean;
  emailTestFeedback: EmailTestFeedback | null;
  backendUrl: string;
  wsStatus: string;
  onChartTimeframeChange: (nextTf: TimeframeType) => void;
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
  strategyTimeframe,
  chartTimeframe,
  alertsEnabled,
  emailStatus,
  isSendingTestEmail,
  emailTestFeedback,
  backendUrl,
  wsStatus,
  onChartTimeframeChange,
  onToggleAlerts,
  onSendTestEmail,
}: TopBarProps) {
  const emailReady = Boolean(emailStatus?.enabled && emailStatus?.configured);

  return (
    <header className="topbar">
      <div className="brand">
        <h1>GabTrade</h1>
        <span className="version-tag">
          v{version} · Binance Live · Silnik {strategyTimeframe}
        </span>
      </div>

      <div className="topbar-controls">
        <div className="segmented-group" role="group" aria-label="Interwał wykresu">
          {TIMEFRAMES.map((tf) => (
            <button
              key={tf}
              type="button"
              className={`seg-btn ${chartTimeframe === tf ? "active" : ""}`}
              onClick={() => onChartTimeframeChange(tf)}
              title={`Podgląd wykresu ${tf} (silnik sygnałowy: ${strategyTimeframe})`}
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
          {alertsEnabled ? (
            <svg
              width="14"
              height="14"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
              aria-hidden="true"
            >
              <path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9" />
              <path d="M13.73 21a2 2 0 0 1-3.46 0" />
            </svg>
          ) : (
            <svg
              width="14"
              height="14"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
              aria-hidden="true"
            >
              <path d="M13.73 21a2 2 0 0 1-3.46 0" />
              <path d="M18.63 13A17.89 17.89 0 0 1 18 8" />
              <path d="M6.26 6.26A5.86 5.86 0 0 0 6 8c0 7-3 9-3 9h14" />
              <path d="M18 8a6 6 0 0 0-9.33-5" />
              <line x1="1" y1="1" x2="23" y2="23" />
            </svg>
          )}
          <span>{alertsEnabled ? "Alerty ON" : "Alerty OFF"}</span>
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
