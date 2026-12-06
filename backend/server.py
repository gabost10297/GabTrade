import argparse
import sys
from pathlib import Path

import uvicorn
import yaml
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

def get_resource_path(relative_path: str) -> Path:
    """Zwraca poprawną ścieżkę zarówno w dev (Docker), jak i w binarce PyInstallera."""
    base_path = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base_path / relative_path

def load_markets_summary() -> list[str]:
    cfg_path = get_resource_path("config/markets.yaml")
    if not cfg_path.exists():
        return []
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    return list(raw.get("markets", {}).keys())

app = FastAPI(title="GabTrade Engine", version="0.0.1")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Lokalny backend (127.0.0.1) na potrzeby Electrona i Vite
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/health")
def health():
    return {
        "status": "ok",
        "version": app.version,
        "packaged": hasattr(sys, "_MEIPASS"),
        "markets": load_markets_summary(),
    }

@app.websocket("/ws")
async def market_stream(ws: WebSocket):
    await ws.accept()
    try:
        await ws.send_json(
            {
                "type": "welcome",
                "version": app.version,
                "markets": load_markets_summary(),
            }
        )
        while True:
            msg = await ws.receive_text()
            if msg == "ping":
                await ws.send_text("pong")
    except WebSocketDisconnect:
        pass

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")