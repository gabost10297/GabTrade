from fastapi import APIRouter, Depends, HTTPException, WebSocket, status
from pydantic import BaseModel

from engine.models import FeedMode, TimeframeType
from engine.settings import AppSettings
from engine.strategy_engine import StrategyEngine

from .auth import make_token_verifier
from .ws import ConnectionManager


class EngineConfigPayload(BaseModel):
    feed: FeedMode | None = None
    timeframe: TimeframeType | None = None


def create_api_router(
    engine: StrategyEngine,
    ws_manager: ConnectionManager,
    settings: AppSettings,
    app_version: str,
) -> APIRouter:
    router = APIRouter()
    verify_token = make_token_verifier(settings.api_token)
    auth_dep = [Depends(verify_token)]

    @router.get("/health", dependencies=auth_dep)
    def health():
        return {
            "status": "ok",
            "version": app_version,
            "packaged": settings.is_packaged,
            "markets": engine.symbols,
            "feed": engine.feed_mode,
            "timeframe": engine.timeframe,
        }

    @router.post("/engine/config", dependencies=auth_dep)
    async def update_engine_config(payload: EngineConfigPayload):
        target_feed = payload.feed or engine.feed_mode
        target_tf = payload.timeframe or engine.timeframe
        await engine.configure(target_feed, target_tf)
        await ws_manager.broadcast_full_state()
        return {
            "status": "ok",
            "feed": engine.feed_mode,
            "timeframe": engine.timeframe,
        }

    @router.get("/markets/overview", dependencies=auth_dep)
    def markets_overview():
        return {
            "feed": engine.feed_mode,
            "timeframe": engine.timeframe,
            "markets": engine.get_overview(),
        }

    @router.get("/markets/{symbol}/snapshot", dependencies=auth_dep)
    def market_snapshot(symbol: str):
        normalized = symbol.upper()
        if not engine.has_symbol(normalized):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Unknown symbol"
            )
        return engine.get_snapshot(normalized)

    @router.get("/signals", dependencies=auth_dep)
    def signal_log(limit: int = 30):
        safe_limit = max(1, min(limit, 50))
        return {"signals": engine.get_signal_log(limit=safe_limit)}

    @router.websocket("/ws")
    async def market_stream(ws: WebSocket):
        await ws_manager.handle_websocket(ws)

    return router
