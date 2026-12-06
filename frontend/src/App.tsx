import { useEffect, useState } from "react";

interface HealthResponse {
  status: string;
  version: string;
  packaged: boolean;
  markets: string[];
}

export default function App() {
  const [backendUrl, setBackendUrl] = useState<string>("");
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [wsStatus, setWsStatus] = useState<string>("Łączenie...");
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let ws: WebSocket | null = null;

    async function connect() {
      try {
        const { url, token } = await window.tradingDesk.getBackendConfig();
        setBackendUrl(url);

        const res = await fetch(`${url}/health`, {
          headers: { "X-App-Token": token },
        });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data: HealthResponse = await res.json();
        setHealth(data);

        const wsUrl = url.replace(/^http/, "ws") + "/ws";
        ws = new WebSocket(wsUrl);
        ws.onopen = () => {
          setWsStatus("Autoryzacja...");
          ws?.send(JSON.stringify({ type: "auth", token }));
        };
        ws.onmessage = (e) => {
          if (e.data === "pong") {
            setWsStatus("Połączono (auth + ping/pong OK)");
            return;
          }
          try {
            const payload = JSON.parse(e.data);
            if (payload.type === "welcome") {
              setWsStatus("Zautoryzowano — wysyłam ping...");
              ws?.send("ping");
            }
          } catch {
            // Ignorujemy nieoczekiwane ramki tekstowe
          }
        };
        ws.onerror = () => setWsStatus("Błąd WebSocket");
        ws.onclose = (e) => {
          if (e.code === 1008) setWsStatus("Odrzucono autoryzację (1008)");
        };
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      }
    }

    connect();
    return () => ws?.close();
  }, []);

  return (
    <div style={{ padding: 24, maxWidth: 680 }}>
      <h1 style={{ marginTop: 0 }}>GabTrade v0.0.1</h1>
      <p>
        Backend: <code>{backendUrl || "..."}</code>
      </p>
      <p>
        WebSocket: <strong>{wsStatus}</strong>
      </p>

      {error && (
        <div style={{ padding: 12, background: "#7f1d1d", borderRadius: 6 }}>
          Błąd połączenia: {error}
        </div>
      )}

      {health && (
        <pre
          style={{
            padding: 16,
            background: "#1e293b",
            borderRadius: 8,
            overflow: "auto",
          }}
        >
          {JSON.stringify(health, null, 2)}
        </pre>
      )}
    </div>
  );
}