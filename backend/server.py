import argparse
import asyncio
import logging
import sys
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from api import ConnectionManager, create_api_router
from engine.candle_store import CandleStore
from engine.email_notifier import EmailNotifier
from engine.settings import AppSettings, get_resource_path, load_app_settings
from engine.strategy_engine import StrategyEngine

APP_VERSION = "0.3.3"

logger = logging.getLogger("gabtrade.server")


def _configure_logging() -> None:
    pkg_logger = logging.getLogger("gabtrade")
    pkg_logger.setLevel(logging.INFO)
    if not pkg_logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        pkg_logger.addHandler(handler)
    pkg_logger.propagate = False


def create_app(settings: AppSettings | None = None) -> FastAPI:
    _configure_logging()
    active_settings = settings or load_app_settings()
    store = CandleStore()
    email_notifier = EmailNotifier(active_settings.email, store=store)

    engine = StrategyEngine(
        config_path=get_resource_path("config/markets.yaml"),
        feed_mode=active_settings.default_feed,
        timeframe=active_settings.default_timeframe,
        replay_interval_sec=active_settings.replay_interval_sec,
        binance_poll_sec=active_settings.binance_poll_sec,
        email_notifier=email_notifier,
        store=store,
    )
    ws_manager = ConnectionManager(
        engine=engine,
        settings=active_settings,
        app_version=APP_VERSION,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        logger.info(
            "Uruchamianie GabTrade Engine v%s (feed=%s, timeframe=%s, db=%s)",
            APP_VERSION,
            active_settings.default_feed,
            active_settings.default_timeframe,
            store.db_path,
        )
        await engine.initialize()
        task = asyncio.create_task(ws_manager.feed_loop())
        logger.info("Headless daemon uruchomiony — pętla tła aktywna bez UI")
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            engine.close()
            store.close()
            logger.info("GabTrade Engine zatrzymany")

    application = FastAPI(
        title="GabTrade Engine",
        version=APP_VERSION,
        docs_url=None if active_settings.is_packaged else "/docs",
        redoc_url=None if active_settings.is_packaged else "/redoc",
        openapi_url=None if active_settings.is_packaged else "/openapi.json",
        lifespan=lifespan,
    )
    application.add_middleware(
        CORSMiddleware,
        allow_origins=list(active_settings.allowed_origins),
        allow_methods=["GET", "POST"],
        allow_headers=["X-App-Token", "Content-Type"],
    )
    application.include_router(
        create_api_router(
            engine=engine,
            ws_manager=ws_manager,
            settings=active_settings,
            app_version=APP_VERSION,
            email_notifier=email_notifier,
        )
    )
    return application


settings = load_app_settings()
app = create_app(settings)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    bind_host = "127.0.0.1" if settings.is_packaged else args.host
    uvicorn.run(app, host=bind_host, port=args.port, log_level="info")
