import {
  RegimeType,
  SignalLogEntry,
  SignalOutcome,
  SignalType,
  TimeframeType,
} from "../types/market";

export const TIMEFRAMES: readonly TimeframeType[] = ["M5", "M15", "H1"];

export const REGIME_LABELS: Record<RegimeType, string> = {
  TREND_UP: "Trend wzrostowy",
  TREND_DOWN: "Trend spadkowy",
  RANGING: "Konsolidacja",
  HIGH_SPREAD: "Zbyt wysoki spread",
  OUT_OF_SESSION: "Poza sesją",
};

export function formatNumber(val: number | null | undefined, digits = 2): string {
  if (val === null || val === undefined) return "—";
  return val.toFixed(digits);
}

export function formatSigned(val: number | null | undefined, digits = 2): string {
  if (val === null || val === undefined) return "—";
  const prefix = val > 0 ? "+" : "";
  return `${prefix}${val.toFixed(digits)}`;
}

export function formatSignalTime(unixSec: number): string {
  return new Date(unixSec * 1000).toLocaleString("pl-PL", {
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function signalBadgeClass(signal: SignalType): string {
  if (signal === "BUY") return "badge-buy";
  if (signal === "SELL") return "badge-sell";
  return "badge-wait";
}

export function outcomeBadgeClass(outcome: SignalOutcome): string {
  if (outcome === "WIN") return "outcome-win";
  if (outcome === "LOSS") return "outcome-loss";
  if (outcome === "BE" || outcome === "EOD_CLOSE") return "outcome-be";
  return "outcome-open";
}

export function outcomeLabel(item: SignalLogEntry): string {
  if (item.outcome === "WIN") {
    return `ZYSK (${formatSigned(item.pnl_r, 1)}R)`;
  }
  if (item.outcome === "LOSS") {
    return `STRATA (${formatSigned(item.pnl_r, 1)}R)`;
  }
  if (item.outcome === "EOD_CLOSE") {
    return `EOD (${formatSigned(item.pnl_r, 2)}R)`;
  }
  if (item.outcome === "BE") {
    return "BE (0.0R)";
  }
  return item.is_breakeven ? "W TOKU (BE)" : "W TOKU";
}
