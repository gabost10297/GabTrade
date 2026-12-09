import { useCallback, useEffect, useRef, useState } from "react";
import {
  FeedMode,
  HealthResponse,
  MarketSnapshot,
  MarketUpdateEvent,
  SignalLogEntry,
  StrategyEvaluation,
  TimeframeType,
  WsServerMessage,
} from "../types/market";
import { playSignalAlertTone } from "../utils/alertSound";

const ALERTS_STORAGE_KEY = "gabtrade:alertsEnabled";

function loadInitialAlertsEnabled(): boolean {
  try {
    const saved = window.localStorage.getItem(ALERTS_STORAGE_KEY);
    if (saved === "false") return false;
    return true;
  } catch {
    return true;
  }
}

export interface MarketStreamState {
  backendUrl: string;
  health: HealthResponse | null;
  wsStatus: string;
  error: string | null;
  feedMode: FeedMode;
  timeframe: TimeframeType;
  isSwitching: boolean;
  alertsEnabled: boolean;
  markets: string[];
  activeSymbol: string;
  overview: Record<string, StrategyEvaluation>;
  snapshot: MarketSnapshot | null;
  liveUpdate: MarketUpdateEvent | null;
  signalLog: SignalLogEntry[];
  selectMarket: (symbol: string) => void;
  updateConfig: (nextFeed: FeedMode, nextTf: TimeframeType) => void;
  toggleAlerts: () => void;
}

function upsertSignalLog(
  prev: SignalLogEntry[],
  incoming: SignalLogEntry
): SignalLogEntry[] {
  const idx = prev.findIndex((item) => item.id === incoming.id);
  if (idx !== -1) {
    const next = [...prev];
    next[idx] = incoming;
    return next;
  }
  return [incoming, ...prev].slice(0, 50);
}

function computeDistancePct(entry: number, level: number): number {
  if (entry <= 0) return 0;
  return Number(((Math.abs(entry - level) / entry) * 100).toFixed(2));
}

export function useMarketStream(): MarketStreamState {
  const [backendUrl, setBackendUrl] = useState<string>("");
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [wsStatus, setWsStatus] = useState<string>("Łączenie...");
  const [error, setError] = useState<string | null>(null);

  const [feedMode, setFeedMode] = useState<FeedMode>("binance");
  const [timeframe, setTimeframe] = useState<TimeframeType>("M15");
  const [isSwitching, setIsSwitching] = useState<boolean>(false);
  const [alertsEnabled, setAlertsEnabled] = useState<boolean>(
    loadInitialAlertsEnabled
  );

  const [markets, setMarkets] = useState<string[]>([]);
  const [activeSymbol, setActiveSymbol] = useState<string>("GOLD");
  const [overview, setOverview] = useState<Record<string, StrategyEvaluation>>({});
  const [snapshot, setSnapshot] = useState<MarketSnapshot | null>(null);
  const [liveUpdate, setLiveUpdate] = useState<MarketUpdateEvent | null>(null);
  const [signalLog, setSignalLog] = useState<SignalLogEntry[]>([]);

  const wsRef = useRef<WebSocket | null>(null);
  const activeSymbolRef = useRef<string>(activeSymbol);
  const alertsEnabledRef = useRef<boolean>(alertsEnabled);
  const seenOpenSignalIdsRef = useRef<Set<string>>(new Set());

  useEffect(() => {
    activeSymbolRef.current = activeSymbol;
  }, [activeSymbol]);

  useEffect(() => {
    alertsEnabledRef.current = alertsEnabled;
    try {
      window.localStorage.setItem(ALERTS_STORAGE_KEY, String(alertsEnabled));
    } catch {
      // Ignorujemy błędy zapisu w localStorage
    }
  }, [alertsEnabled]);

  useEffect(() => {
    let cancelled = false;

    const applyConfigFields = (feed?: FeedMode, tf?: TimeframeType) => {
      if (feed) setFeedMode(feed);
      if (tf) setTimeframe(tf);
    };

    const handleServerMessage = (msg: WsServerMessage) => {
      switch (msg.type) {
        case "welcome":
          setWsStatus("Połączono (Live)");
          if (Array.isArray(msg.markets) && msg.markets.length > 0) {
            setMarkets(msg.markets);
          }
          applyConfigFields(msg.feed, msg.timeframe);
          break;
        case "config_updated":
          applyConfigFields(msg.feed, msg.timeframe);
          setIsSwitching(false);
          break;
        case "overview":
          if (msg.markets) setOverview(msg.markets);
          applyConfigFields(msg.feed, msg.timeframe);
          break;
        case "snapshot":
          if (!msg.symbol) break;
          setActiveSymbol(msg.symbol);
          activeSymbolRef.current = msg.symbol;
          applyConfigFields(msg.feed, msg.timeframe);
          setSnapshot({
            symbol: msg.symbol,
            feed: msg.feed,
            timeframe: msg.timeframe,
            signals_enabled: msg.signals_enabled,
            htf_bias: msg.htf_bias,
            candles: msg.candles,
            indicators: msg.indicators,
            evaluation: msg.evaluation,
          });
          setLiveUpdate(null);
          setIsSwitching(false);
          break;
        case "market_update":
          if (msg.symbol === activeSymbolRef.current) {
            setLiveUpdate({
              symbol: msg.symbol,
              signals_enabled: msg.signals_enabled,
              htf_bias: msg.htf_bias,
              candle: msg.candle,
              evaluation: msg.evaluation,
            });
          }
          break;
        case "signal_log":
          if (Array.isArray(msg.signals)) {
            for (const entry of msg.signals) {
              seenOpenSignalIdsRef.current.add(entry.id);
            }
            setSignalLog(msg.signals);
          }
          break;
        case "signal_event":
          if (msg.signal) {
            const incoming = msg.signal;
            const isNewLiveSignal =
              incoming.outcome === "OPEN" &&
              (incoming.signal === "BUY" || incoming.signal === "SELL") &&
              !seenOpenSignalIdsRef.current.has(incoming.id);

            seenOpenSignalIdsRef.current.add(incoming.id);
            setSignalLog((prev) => upsertSignalLog(prev, incoming));

            if (isNewLiveSignal && alertsEnabledRef.current) {
              playSignalAlertTone(incoming.signal);
              const slPct =
                incoming.sl_pct ??
                computeDistancePct(incoming.entry, incoming.stop_loss);
              const tpPct =
                incoming.tp_pct ??
                computeDistancePct(incoming.entry, incoming.take_profit);
              void window.gabtrade
                ?.notifySignal({
                  symbol: incoming.symbol,
                  side: incoming.signal,
                  slPct,
                  tpPct,
                  entry: incoming.entry,
                })
                .catch(() => {});
            }
          }
          break;
        case "pong":
          break;
      }
    };

    async function connect() {
      try {
        const { url, token } = await window.tradingDesk.getBackendConfig();
        if (cancelled) return;
        setBackendUrl(url);

        const res = await fetch(`${url}/health`, {
          headers: { "X-App-Token": token },
        });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);

        const data: HealthResponse = await res.json();
        if (cancelled) return;

        setHealth(data);
        setMarkets(data.markets);
        applyConfigFields(data.feed, data.timeframe);
        if (data.markets.length > 0) {
          const initialSym = data.markets.includes("GOLD")
            ? "GOLD"
            : data.markets[0];
          setActiveSymbol(initialSym);
          activeSymbolRef.current = initialSym;
        }

        const wsUrl = url.replace(/^http/, "ws") + "/ws";
        const ws = new WebSocket(wsUrl);
        wsRef.current = ws;

        ws.onopen = () => {
          setWsStatus("Autoryzacja...");
          ws.send(JSON.stringify({ type: "auth", token }));
        };

        ws.onmessage = (event) => {
          if (typeof event.data !== "string" || event.data === "pong") return;
          try {
            handleServerMessage(JSON.parse(event.data) as WsServerMessage);
          } catch {
            // Ignorujemy nieoczekiwane ramki
          }
        };

        ws.onerror = () => {
          if (!cancelled) {
            setWsStatus("Błąd WebSocket");
            setIsSwitching(false);
          }
        };

        ws.onclose = (event) => {
          if (cancelled) return;
          setIsSwitching(false);
          setWsStatus(
            event.code === 1008 ? "Odrzucono autoryzację (1008)" : "Rozłączono"
          );
        };
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : String(err));
        }
      }
    }

    connect();

    return () => {
      cancelled = true;
      wsRef.current?.close();
      wsRef.current = null;
    };
  }, []);

  const selectMarket = useCallback(
    (symbol: string) => {
      if (symbol === activeSymbol) return;
      setActiveSymbol(symbol);
      activeSymbolRef.current = symbol;
      if (wsRef.current?.readyState === WebSocket.OPEN) {
        wsRef.current.send(JSON.stringify({ type: "subscribe", symbol }));
      }
    },
    [activeSymbol]
  );

  const updateConfig = useCallback(
    (nextFeed: FeedMode, nextTf: TimeframeType) => {
      if (isSwitching) return;
      if (nextFeed === feedMode && nextTf === timeframe) return;
      if (wsRef.current?.readyState !== WebSocket.OPEN) return;

      setIsSwitching(true);
      wsRef.current.send(
        JSON.stringify({
          type: "set_config",
          feed: nextFeed,
          timeframe: nextTf,
        })
      );
    },
    [feedMode, timeframe, isSwitching]
  );

  const toggleAlerts = useCallback(() => {
    setAlertsEnabled((prev) => !prev);
  }, []);

  return {
    backendUrl,
    health,
    wsStatus,
    error,
    feedMode,
    timeframe,
    isSwitching,
    alertsEnabled,
    markets,
    activeSymbol,
    overview,
    snapshot,
    liveUpdate,
    signalLog,
    selectMarket,
    updateConfig,
    toggleAlerts,
  };
}
