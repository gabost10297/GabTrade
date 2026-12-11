import { useCallback, useEffect, useRef } from "react";
import {
  ColorType,
  createChart,
  IChartApi,
  IPriceLine,
  ISeriesApi,
  LineStyle,
  UTCTimestamp,
} from "lightweight-charts";
import {
  MarketSnapshot,
  MarketUpdateEvent,
  PriceLineOverlay,
  TimeframeType,
} from "../types/market";

interface MarketChartProps {
  snapshot: MarketSnapshot | null;
  liveUpdate: MarketUpdateEvent | null;
  chartTimeframe: TimeframeType;
  strategyTimeframe: TimeframeType;
  isChartLoading: boolean;
  livePriceLines?: PriceLineOverlay[];
}

const CHART_OPTIONS = {
  layout: {
    background: { type: ColorType.Solid, color: "#0f172a" },
    textColor: "#94a3b8",
  },
  grid: {
    vertLines: { color: "#1e293b" },
    horzLines: { color: "#1e293b" },
  },
  crosshair: {
    vertLine: { color: "#475569", labelBackgroundColor: "#334155" },
    horzLine: { color: "#475569", labelBackgroundColor: "#334155" },
  },
  rightPriceScale: {
    borderColor: "#1e293b",
  },
  timeScale: {
    borderColor: "#1e293b",
    timeVisible: true,
    secondsVisible: false,
  },
} as const;

export function MarketChart({
  snapshot,
  liveUpdate,
  chartTimeframe,
  strategyTimeframe,
  isChartLoading,
  livePriceLines,
}: MarketChartProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const candleSeriesRef = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const emaFastSeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
  const emaSlowSeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
  const priceLinesRef = useRef<IPriceLine[]>([]);
  const lastCandleTimeRef = useRef<number>(0);
  const activeSymbolRef = useRef<string>("");

  const syncPriceLines = useCallback((overlays: PriceLineOverlay[]) => {
    const series = candleSeriesRef.current;
    if (!series) return;

    for (const line of priceLinesRef.current) {
      series.removePriceLine(line);
    }
    priceLinesRef.current = overlays.map((item) =>
      series.createPriceLine({
        price: item.price,
        color: item.color,
        lineWidth: item.id === "entry" ? 2 : 1,
        lineStyle:
          item.style === "dashed" ? LineStyle.Dashed : LineStyle.Solid,
        axisLabelVisible: true,
        title: item.title,
      })
    );
  }, []);

  // Inicjalizacja wykresu i responsywnego ResizeObservera
  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;

    const chart = createChart(container, {
      ...CHART_OPTIONS,
      width: container.clientWidth,
      height: container.clientHeight || 520,
    });

    const candleSeries = chart.addCandlestickSeries({
      upColor: "#22c55e",
      downColor: "#ef4444",
      borderVisible: false,
      wickUpColor: "#22c55e",
      wickDownColor: "#ef4444",
    });

    const emaFastSeries = chart.addLineSeries({
      color: "#38bdf8",
      lineWidth: 2,
      priceLineVisible: false,
      lastValueVisible: false,
      title: "EMA 20",
    });

    const emaSlowSeries = chart.addLineSeries({
      color: "#f59e0b",
      lineWidth: 2,
      priceLineVisible: false,
      lastValueVisible: false,
      title: "EMA 50",
    });

    chartRef.current = chart;
    candleSeriesRef.current = candleSeries;
    emaFastSeriesRef.current = emaFastSeries;
    emaSlowSeriesRef.current = emaSlowSeries;

    const observer = new ResizeObserver((entries) => {
      const entry = entries[0];
      if (!entry) return;
      const { width, height } = entry.contentRect;
      if (width > 0 && height > 0) {
        chart.applyOptions({ width, height });
      }
    });
    observer.observe(container);

    return () => {
      observer.disconnect();
      chart.remove();
      chartRef.current = null;
      candleSeriesRef.current = null;
      emaFastSeriesRef.current = null;
      emaSlowSeriesRef.current = null;
      priceLinesRef.current = [];
    };
  }, []);

  // Załadowanie pełnego snapshotu po starcie lub przełączeniu zakładki rynku
  useEffect(() => {
    if (
      !snapshot ||
      !candleSeriesRef.current ||
      !emaFastSeriesRef.current ||
      !emaSlowSeriesRef.current
    ) {
      return;
    }

    activeSymbolRef.current = snapshot.symbol;
    lastCandleTimeRef.current =
      snapshot.candles.length > 0
        ? snapshot.candles[snapshot.candles.length - 1].time
        : 0;

    candleSeriesRef.current.setData(
      snapshot.candles.map((c) => ({
        time: c.time as UTCTimestamp,
        open: c.open,
        high: c.high,
        low: c.low,
        close: c.close,
      }))
    );

    emaFastSeriesRef.current.setData(
      snapshot.indicators.ema_fast.map((p) => ({
        time: p.time as UTCTimestamp,
        value: p.value,
      }))
    );

    emaSlowSeriesRef.current.setData(
      snapshot.indicators.ema_slow.map((p) => ({
        time: p.time as UTCTimestamp,
        value: p.value,
      }))
    );

    syncPriceLines(snapshot.evaluation?.overlays.price_lines ?? []);
    chartRef.current?.timeScale().fitContent();
  }, [snapshot, syncPriceLines]);

  // Aktualizacja linii poziomów cenowych (Entry/SL/TP) również w podglądzie M5/H1
  useEffect(() => {
    if (!livePriceLines) return;
    syncPriceLines(livePriceLines);
  }, [livePriceLines, syncPriceLines]);

  // Aktualizacja kolejną świecą na żywo z WebSocketu (wyłącznie w natywnym interwale silnika)
  useEffect(() => {
    if (
      !liveUpdate ||
      liveUpdate.symbol !== activeSymbolRef.current ||
      (liveUpdate.timeframe ?? strategyTimeframe) !== chartTimeframe ||
      !candleSeriesRef.current ||
      !emaFastSeriesRef.current ||
      !emaSlowSeriesRef.current
    ) {
      return;
    }

    const { candle, evaluation } = liveUpdate;
    if (candle.time < lastCandleTimeRef.current) {
      return;
    }
    lastCandleTimeRef.current = candle.time;

    candleSeriesRef.current.update({
      time: candle.time as UTCTimestamp,
      open: candle.open,
      high: candle.high,
      low: candle.low,
      close: candle.close,
    });

    const emaFastPt = evaluation.overlays.ema_fast_point;
    const emaSlowPt = evaluation.overlays.ema_slow_point;

    emaFastSeriesRef.current.update({
      time: emaFastPt.time as UTCTimestamp,
      value: emaFastPt.value,
    });

    emaSlowSeriesRef.current.update({
      time: emaSlowPt.time as UTCTimestamp,
      value: emaSlowPt.value,
    });

    syncPriceLines(evaluation.overlays.price_lines);
  }, [liveUpdate, chartTimeframe, strategyTimeframe, syncPriceLines]);

  const isPreviewTimeframe = chartTimeframe !== strategyTimeframe;

  return (
    <div className="chart-shell">
      <div className="chart-legend">
        <span className="legend-item">
          <i className="dot dot-fast" /> EMA 20
        </span>
        <span className="legend-item">
          <i className="dot dot-slow" /> EMA 50
        </span>
        {isPreviewTimeframe && (
          <span className="chart-tf-pill">
            Podgląd {chartTimeframe} (silnik {strategyTimeframe})
          </span>
        )}
      </div>
      {isChartLoading && (
        <div className="chart-loading-pill" role="status" aria-live="polite">
          Ładowanie świec {chartTimeframe}...
        </div>
      )}
      <div ref={containerRef} className="chart-canvas" />
    </div>
  );
}
