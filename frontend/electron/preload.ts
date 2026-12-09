import { contextBridge, ipcRenderer } from "electron";

interface SignalNotifyInput {
  symbol: string;
  side: "BUY" | "SELL";
  slPct?: number;
  tpPct?: number;
  entry: number;
}

contextBridge.exposeInMainWorld("tradingDesk", {
  getBackendConfig: (): Promise<{ url: string; token: string }> =>
    ipcRenderer.invoke("backend:config"),
});

contextBridge.exposeInMainWorld("gabtrade", {
  notifySignal: (payload: SignalNotifyInput): Promise<boolean> =>
    ipcRenderer.invoke("signal:notify", payload),
});
