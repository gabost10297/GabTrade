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

export interface MarketStreamState {
  backendUrl: string;
  health: HealthResponse | null;
  wsStatus: string;
  error: string | null;
  feedMode: FeedMode;
  timeframe: TimeframeType;
  isSwitching: boolean;
  markets: string[];
  activeSymbol: string;
  overview: Record<string, StrategyEvaluation>;
  snapshot: MarketSnapshot | null;
  liveUpdate: MarketUpdateEvent | null;
  signalLog: SignalLogEntry[];
  selectMarket: (symbol: string) => void;
  updateConfig: (nextFeed: FeedMode, nextTf: TimeframeType) => void;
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

export function useMarketStream(): MarketStreamState {
  const [backendUrl, setBackendUrl] = useState<string>("");
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [wsStatus, setWsStatus] = useState<string>("Łączenie...");
  const [error, setError] = useState<string | null>(null);

  const [feedMode, setFeedMode] = useState<FeedMode>("binance");
  const [timeframe, setTimeframe] = useState<TimeframeType>("M5");
  const [isSwitching, setIsSwitching] = useState<boolean>(false);

  const [markets, setMarkets] = useState<string[]>([]);
  const [activeSymbol, setActiveSymbol] = useState<string>("US500");
  const [overview, setOverview] = useState<Record<string, StrategyEvaluation>>({});
  const [snapshot, setSnapshot] = useState<MarketSnapshot | null>(null);
  const [liveUpdate, setLiveUpdate] = useState<MarketUpdateEvent | null>(null);
  const [signalLog, setSignalLog] = useState<SignalLogEntry[]>([]);

  const wsRef = useRef<WebSocket | null>(null);
  const activeSymbolRef = useRef<string>(activeSymbol);

  useEffect(() => {
    activeSymbolRef.current = activeSymbol;
  }, [activeSymbol]);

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
              candle: msg.candle,
              evaluation: msg.evaluation,
            });
          }
          break;
        case "signal_log":
          if (Array.isArray(msg.signals)) setSignalLog(msg.signals);
          break;
        case "signal_event":
          if (msg.signal) {
            setSignalLog((prev) => upsertSignalLog(prev, msg.signal));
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
          setActiveSymbol(data.markets[0]);
          activeSymbolRef.current = data.markets[0];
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

  return {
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
  };
}
