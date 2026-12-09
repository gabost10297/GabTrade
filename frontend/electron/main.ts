import { app, BrowserWindow, ipcMain, Notification } from "electron";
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

interface ValidatedSignalPayload {
  symbol: string;
  side: "BUY" | "SELL";
  profileId?: string;
  entry: number;
  slPct?: number;
  tpPct?: number;
}

function sanitizeSignalText(value: unknown, maxLen: number): string {
  if (typeof value !== "string") return "";
  return value.replace(/[\u0000-\u001F\u007F]/g, "").trim().slice(0, maxLen);
}

function validateSignalPayload(raw: unknown): ValidatedSignalPayload | null {
  if (typeof raw !== "object" || raw === null) return null;
  const candidate = raw as Record<string, unknown>;

  const symbol = sanitizeSignalText(candidate.symbol, 16).toUpperCase();
  if (!/^[A-Z0-9_-]{1,16}$/.test(symbol)) return null;

  if (candidate.side !== "BUY" && candidate.side !== "SELL") return null;

  if (
    typeof candidate.entry !== "number" ||
    !Number.isFinite(candidate.entry) ||
    candidate.entry <= 0
  ) {
    return null;
  }

  const parsePct = (val: unknown): number | undefined => {
    if (val === undefined || val === null) return undefined;
    if (typeof val !== "number" || !Number.isFinite(val) || val < 0 || val > 100) {
      return undefined;
    }
    return val;
  };

  const rawProfileId = sanitizeSignalText(candidate.profileId, 24).toUpperCase();
  const profileId = /^[A-Z0-9_-]{1,24}$/.test(rawProfileId)
    ? rawProfileId
    : undefined;

  return {
    symbol,
    side: candidate.side,
    profileId,
    entry: candidate.entry,
    slPct: parsePct(candidate.slPct),
    tpPct: parsePct(candidate.tpPct),
  };
}

ipcMain.handle("signal:notify", (event, rawPayload: unknown) => {
  const senderUrl = event.senderFrame?.url ?? "";
  if (!isTrustedUrl(senderUrl)) {
    throw new Error("Untrusted IPC sender");
  }

  const payload = validateSignalPayload(rawPayload);
  if (!payload || !Notification.isSupported()) {
    return false;
  }

  const profilePrefix = payload.profileId ? `[${payload.profileId}] ` : "";
  const title = sanitizeSignalText(
    `GabTrade: ${profilePrefix}${payload.symbol} ${payload.side}`,
    64
  );
  const parts = [`Entry ${payload.entry.toFixed(2)}`];
  if (payload.slPct !== undefined) {
    parts.push(`SL -${payload.slPct.toFixed(2)}%`);
  }
  if (payload.tpPct !== undefined) {
    parts.push(`TP +${payload.tpPct.toFixed(2)}%`);
  }
  const body = sanitizeSignalText(parts.join(" | "), 160);

  new Notification({
    title,
    body,
    silent: true,
  }).show();
  return true;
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
