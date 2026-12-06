import { app, BrowserWindow, ipcMain, session } from "electron";
import { ChildProcess, spawn } from "node:child_process";
import crypto from "node:crypto";
import net from "node:net";
import path from "node:path";
import { pathToFileURL } from "node:url";

if (process.env.WSL_DISTRO_NAME || process.env.DISABLE_GPU === "1") {
  app.disableHardwareAcceleration();
}

const isDev = !app.isPackaged;
const devServerUrl = process.env.VITE_DEV_SERVER_URL || "http://localhost:5173";
const rendererHtmlPath = path.join(__dirname, "../dist-renderer/index.html");
const rendererFileUrl = pathToFileURL(rendererHtmlPath).href;

const apiToken = isDev
  ? (process.env.GABTRADE_API_TOKEN ?? "dev-local-token")
  : crypto.randomBytes(32).toString("hex");

let mainWindow: BrowserWindow | null = null;
let backendProcess: ChildProcess | null = null;
let backendUrl = process.env.BACKEND_URL || "http://127.0.0.1:8000";

function isTrustedUrl(url: string): boolean {
  if (isDev) {
    return url.startsWith(devServerUrl);
  }
  return (
    url === rendererFileUrl ||
    url.startsWith(`${rendererFileUrl}#`) ||
    url.startsWith(`${rendererFileUrl}?`)
  );
}

function setupSessionSecurity(activeBackendUrl: string): void {
  const wsBackendOrigin = activeBackendUrl.replace(/^http/, "ws");
  const wsDevOrigin = devServerUrl.replace(/^http/, "ws");

  const csp = isDev
    ? `default-src 'self' ${devServerUrl}; script-src 'self' 'unsafe-inline' ${devServerUrl}; style-src 'self' 'unsafe-inline'; connect-src 'self' ${devServerUrl} ${wsDevOrigin} ${activeBackendUrl} ${wsBackendOrigin}; img-src 'self' data:; object-src 'none'; base-uri 'none';`
    : `default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self' ${activeBackendUrl} ${wsBackendOrigin}; img-src 'self' data:; font-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none';`;

  session.defaultSession.webRequest.onHeadersReceived((details, callback) => {
    callback({
      responseHeaders: {
        ...details.responseHeaders,
        "Content-Security-Policy": [csp],
      },
    });
  });

  // Odrzucaj wszystkie prośby o uprawnienia (kamera, mikrofon, lokalizacja, powiadomienia)
  session.defaultSession.setPermissionRequestHandler((_wc, _perm, cb) => cb(false));
  session.defaultSession.setPermissionCheckHandler(() => false);
}

function findFreePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      const port = typeof addr === "object" && addr ? addr.port : 8000;
      server.close(() => resolve(port));
    });
    server.on("error", reject);
  });
}

async function waitForBackend(url: string, token: string, timeoutMs = 15000): Promise<void> {
  const startedAt = Date.now();
  while (Date.now() - startedAt < timeoutMs) {
    try {
      const res = await fetch(`${url}/health`, {
        headers: { "X-App-Token": token },
      });
      if (res.ok) return;
    } catch {
      // Backend jeszcze się uruchamia
    }
    await new Promise((r) => setTimeout(r, 250));
  }
  throw new Error(`Backend nie odpowiedział w czasie ${timeoutMs} ms (${url})`);
}

async function startPackagedBackend(): Promise<string> {
  const port = await findFreePort();
  const binaryPath = path.join(process.resourcesPath, "backend", "engine-server");

  backendProcess = spawn(binaryPath, ["--port", String(port)], {
    env: {
      ...process.env,
      GABTRADE_API_TOKEN: apiToken,
      GABTRADE_PACKAGED: "1",
    },
    stdio: ["ignore", "pipe", "pipe"],
  });

  backendProcess.stdout?.on("data", (d) => console.log(`[engine] ${d.toString().trim()}`));
  backendProcess.stderr?.on("data", (d) => console.error(`[engine:err] ${d.toString().trim()}`));
  backendProcess.on("exit", (code) => {
    console.log(`[engine] zakończony z kodem ${code}`);
    backendProcess = null;
  });

  const url = `http://127.0.0.1:${port}`;
  await waitForBackend(url, apiToken);
  return url;
}

function stopPackagedBackend(): void {
  if (!backendProcess || backendProcess.exitCode !== null) return;
  const proc = backendProcess;
  proc.kill("SIGTERM");
  setTimeout(() => {
    if (proc.exitCode === null && proc.signalCode === null) {
      proc.kill("SIGKILL");
    }
  }, 2000);
}

async function createWindow(): Promise<void> {
  if (app.isPackaged) {
    backendUrl = await startPackagedBackend();
  } else {
    console.log(`[dev] Łączenie z backendem w Dockerze: ${backendUrl}`);
  }

  // Konfigurujemy CSP i blokady uprawnień dopiero po poznaniu docelowego portu backendu
  setupSessionSecurity(backendUrl);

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