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
        const url = await window.gabTrade.getBackendUrl();
        setBackendUrl(url);

        const res = await fetch(`${url}/health`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data: HealthResponse = await res.json();
        setHealth(data);

        const wsUrl = url.replace(/^http/, "ws") + "/ws";
        ws = new WebSocket(wsUrl);
        ws.onopen = () => {
          setWsStatus("Połączono — wysyłam ping...");
          ws?.send("ping");
        };
        ws.onmessage = (e) => {
          if (e.data === "pong") {
            setWsStatus("Połączono (ping/pong OK)");
          }
        };
        ws.onerror = () => setWsStatus("Błąd WebSocket");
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