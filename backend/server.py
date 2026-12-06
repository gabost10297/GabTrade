import argparse
import asyncio
import os
import secrets
import sys
from pathlib import Path

import uvicorn
import yaml
from fastapi import (
    Depends,
    FastAPI,
    Header,
    HTTPException,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.middleware.cors import CORSMiddleware

IS_PACKAGED = os.getenv("GABTRADE_PACKAGED") == "1" or hasattr(sys, "_MEIPASS")
API_TOKEN = os.getenv("GABTRADE_API_TOKEN")
if not API_TOKEN:
    raise RuntimeError("Brak wymaganego GABTRADE_API_TOKEN w zmiennych środowiskowych")

app = FastAPI(
    title="GabTrade Engine",
    version="0.0.2",
    docs_url=None if IS_PACKAGED else "/docs",
    redoc_url=None if IS_PACKAGED else "/redoc",
    openapi_url=None if IS_PACKAGED else "/openapi.json",
)

# W dev pozwalamy tylko na Vite; w prod bez wildcarda "*"
allowed_origins = ["null"] if IS_PACKAGED else ["http://localhost:5173"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_methods=["GET", "POST"],
    allow_headers=["X-App-Token", "Content-Type"],
)


def verify_token(x_app_token: str | None = Header(default=None)) -> None:
    if not x_app_token or not secrets.compare_digest(x_app_token, API_TOKEN):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized",
        )


def get_resource_path(relative_path: str) -> Path:
    """Zwraca poprawną ścieżkę zarówno w dev (Docker), jak i w binarce PyInstallera."""
    base_path = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base_path / relative_path


def load_markets_summary() -> list[str]:
    cfg_path = get_resource_path("config/markets.yaml")
    if not cfg_path.exists():
        return []
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        return []
    markets = raw.get("markets", {})
    return list(markets.keys()) if isinstance(markets, dict) else []


@app.get("/health", dependencies=[Depends(verify_token)])
def health():
    return {
        "status": "ok",
        "version": app.version,
        "packaged": IS_PACKAGED,
        "markets": load_markets_summary(),
    }


@app.websocket("/ws")
async def market_stream(ws: WebSocket):
    await ws.accept()

    # Pierwsza ramka musi autoryzować sesję (token nie trafia do URL ani logów)
    try:
        auth_msg = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
    except Exception:
        await ws.close(code=1008)
        return

    if not isinstance(auth_msg, dict):
        await ws.close(code=1008)
        return

    token = auth_msg.get("token")
    if (
        auth_msg.get("type") != "auth"
        or not isinstance(token, str)
        or not secrets.compare_digest(token, API_TOKEN)
    ):
        await ws.close(code=1008)
        return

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

    # W wersji spakowanej zawsze wiążemy się wyłącznie z pętlą zwrotną
    bind_host = "127.0.0.1" if IS_PACKAGED else args.host
    uvicorn.run(app, host=bind_host, port=args.port, log_level="info")