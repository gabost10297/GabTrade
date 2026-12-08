import { ChildProcess, spawn } from "node:child_process";
import net from "node:net";
import path from "node:path";

let backendProcess: ChildProcess | null = null;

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

async function waitForBackend(
  url: string,
  token: string,
  timeoutMs = 15000
): Promise<void> {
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

export async function startPackagedBackend(apiToken: string): Promise<string> {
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

  backendProcess.stdout?.on("data", (d) =>
    console.log(`[engine] ${d.toString().trim()}`)
  );
  backendProcess.stderr?.on("data", (d) =>
    console.error(`[engine:err] ${d.toString().trim()}`)
  );
  backendProcess.on("exit", (code) => {
    console.log(`[engine] zakończony z kodem ${code}`);
    backendProcess = null;
  });

  const url = `http://127.0.0.1:${port}`;
  await waitForBackend(url, apiToken);
  return url;
}

export function stopPackagedBackend(): void {
  if (!backendProcess || backendProcess.exitCode !== null) return;
  const proc = backendProcess;
  proc.kill("SIGTERM");
  setTimeout(() => {
    if (proc.exitCode === null && proc.signalCode === null) {
      proc.kill("SIGKILL");
    }
  }, 2000);
}
