import { contextBridge, ipcRenderer } from "electron";

contextBridge.exposeInMainWorld("gabTrade", {
  getBackendUrl: (): Promise<string> => ipcRenderer.invoke("backend:get-url"),
});