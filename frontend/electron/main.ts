import { app, BrowserWindow, ipcMain } from "electron";
import { ChildProcess, spawn } from "node:child_process";
import net from "node:net";
import path from "node:path";

let mainWindow: BrowserWindow | null = null;
let backendProcess: ChildProcess | null = null;
let backendUrl = process.env.BACKEND_URL || "http://127.0.0.1:8000";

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

async function waitForBackend(url: string, timeoutMs = 15000): Promise<void> {
  const startedAt = Date.now();
  while (Date.now() - startedAt < timeoutMs) {
    try {
      const res = await fetch(`${url}/health`);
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

  backendProcess = spawn(binaryPath, ["--host", "127.0.0.1", "--port", String(port)], {
    stdio: ["ignore", "pipe", "pipe"],
  });

  backendProcess.stdout?.on("data", (d) => console.log(`[engine] ${d.toString().trim()}`));
  backendProcess.stderr?.on("data", (d) => console.error(`[engine:err] ${d.toString().trim()}`));
  backendProcess.on("exit", (code) => {
    console.log(`[engine] zakończony z kodem ${code}`);
    backendProcess = null;
  });

  const url = `http://127.0.0.1:${port}`;
  await waitForBackend(url);
  return url;
}

function stopPackagedBackend(): void {
  if (!backendProcess || backendProcess.killed) return;
  const proc = backendProcess;
  proc.kill("SIGTERM");
  setTimeout(() => {
    if (!proc.killed) proc.kill("SIGKILL");
  }, 2000);
}

async function createWindow(): Promise<void> {
  if (app.isPackaged) {
    backendUrl = await startPackagedBackend();
  } else {
    console.log(`[dev] Łączenie z backendem w Dockerze: ${backendUrl}`);
  }

  mainWindow = new BrowserWindow({
    width: 1400,
    height: 900,
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });

  if (!app.isPackaged && process.env.VITE_DEV_SERVER_URL) {
    await mainWindow.loadURL(process.env.VITE_DEV_SERVER_URL);
  } else {
    await mainWindow.loadFile(path.join(__dirname, "../dist-renderer/index.html"));
  }
}

ipcMain.handle("backend:get-url", () => backendUrl);

if (process.env.WSL_DISTRO_NAME || process.env.DISABLE_GPU === "1") {
  app.disableHardwareAcceleration();
} 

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