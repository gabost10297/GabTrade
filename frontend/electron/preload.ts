import { contextBridge, ipcRenderer } from "electron";

contextBridge.exposeInMainWorld("tradingDesk", {
  getBackendConfig: (): Promise<{ url: string; token: string }> =>
    ipcRenderer.invoke("backend:config"),
});