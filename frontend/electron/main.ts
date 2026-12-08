import { app, BrowserWindow, ipcMain } from "electron";
import path from "node:path";
import { pathToFileURL } from "node:url";
import {
  startPackagedBackend,
  stopPackagedBackend,
} from "./backendProcess";
import {
  isTrustedRendererUrl,
  resolveApiToken,
  setupSessionSecurity,
} from "./security";

if (process.env.WSL_DISTRO_NAME || process.env.DISABLE_GPU === "1") {
  app.disableHardwareAcceleration();
}

const isDev = !app.isPackaged;
const devServerUrl = process.env.VITE_DEV_SERVER_URL || "http://localhost:5173";
const rendererHtmlPath = path.join(__dirname, "../dist-renderer/index.html");
const rendererFileUrl = pathToFileURL(rendererHtmlPath).href;
const apiToken = resolveApiToken();

let mainWindow: BrowserWindow | null = null;
let backendUrl = process.env.BACKEND_URL || "http://127.0.0.1:8000";

function isTrustedUrl(url: string): boolean {
  return isTrustedRendererUrl(url, isDev, devServerUrl, rendererFileUrl);
}

async function createWindow(): Promise<void> {
  if (app.isPackaged) {
    backendUrl = await startPackagedBackend(apiToken);
  } else {
    console.log(`[dev] Łączenie z backendem w Dockerze: ${backendUrl}`);
  }

  // Konfigurujemy CSP i blokady uprawnień dopiero po poznaniu docelowego portu backendu
  setupSessionSecurity(backendUrl, isDev, devServerUrl);

  mainWindow = new BrowserWindow({
    width: 1400,
    height: 900,
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      webSecurity: true,
      allowRunningInsecureContent: false,
      webviewTag: false,
      navigateOnDragDrop: false,
      devTools: isDev,
    },
  });

  mainWindow.webContents.setWindowOpenHandler(() => ({ action: "deny" }));

  mainWindow.webContents.on("will-navigate", (event, url) => {
    if (!isTrustedUrl(url)) event.preventDefault();
  });

  mainWindow.webContents.on("will-attach-webview", (event) => {
    event.preventDefault();
  });

  mainWindow.on("closed", () => {
    mainWindow = null;
  });

  if (isDev && process.env.VITE_DEV_SERVER_URL) {
    await mainWindow.loadURL(devServerUrl);
  } else {
    await mainWindow.loadFile(rendererHtmlPath);
  }
}

ipcMain.handle("backend:config", (event) => {
  const senderUrl = event.senderFrame?.url ?? "";
  if (!isTrustedUrl(senderUrl)) {
    throw new Error("Untrusted IPC sender");
  }
  return { url: backendUrl, token: apiToken };
});

app.whenReady().then(createWindow).catch((err) => {
  console.error("Błąd startu aplikacji:", err);
  app.quit();
});

app.on("before-quit", () => {
  stopPackagedBackend();
});

app.on("window-all-closed", () => {
  if (process.platform !== "darwin") app.quit();
});
