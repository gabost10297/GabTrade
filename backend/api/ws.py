import asyncio
import json
import logging
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect

from engine.models import FeedMode, TimeframeType
from engine.settings import AppSettings
from engine.strategy_engine import StrategyEngine

from .auth import is_valid_token

logger = logging.getLogger("gabtrade.ws")


class ConnectionManager:
    """Zarządza aktywnymi połączeniami WebSocket i rozsyłaniem aktualizacji rynku."""

    def __init__(
        self,
        engine: StrategyEngine,
        settings: AppSettings,
        app_version: str,
    ) -> None:
        self._engine = engine
        self._settings = settings
        self._app_version = app_version
        self._subscriptions: dict[WebSocket, str] = {}

    @staticmethod
    async def _safe_send(ws: WebSocket, payload: dict[str, Any]) -> bool:
        try:
            await ws.send_json(payload)
            return True
        except Exception:
            return False

    def _overview_payload(self) -> dict[str, Any]:
        return {
            "type": "overview",
            "feed": self._engine.feed_mode,
            "timeframe": self._engine.timeframe,
            "markets": self._engine.get_overview(),
        }

    def _snapshot_payload(self, symbol: str) -> dict[str, Any]:
        return {"type": "snapshot", **self._engine.get_snapshot(symbol)}

    def _signal_log_payload(self) -> dict[str, Any]:
        return {"type": "signal_log", "signals": self._engine.get_signal_log(limit=50)}

    def _config_updated_payload(self) -> dict[str, Any]:
        return {
            "type": "config_updated",
            "feed": self._engine.feed_mode,
            "timeframe": self._engine.timeframe,
        }

    def _prune_dead(self, dead_sockets: set[WebSocket]) -> None:
        for ws in dead_sockets:
            self._subscriptions.pop(ws, None)

    async def broadcast_full_state(self) -> None:
        if not self._subscriptions:
            return

        config_msg = self._config_updated_payload()
        overview_msg = self._overview_payload()
        signal_log_msg = self._signal_log_payload()
        dead_sockets: set[WebSocket] = set()

        for ws, active_symbol in list(self._subscriptions.items()):
            ok = (
                await self._safe_send(ws, config_msg)
                and await self._safe_send(ws, overview_msg)
                and await self._safe_send(ws, self._snapshot_payload(active_symbol))
                and await self._safe_send(ws, signal_log_msg)
            )
            if not ok:
                dead_sockets.add(ws)

        self._prune_dead(dead_sockets)

    async def feed_loop(self) -> None:
        while True:
            await asyncio.sleep(self._engine.poll_interval_sec)
            try:
                updates, changed_signals = await self._engine.step_all()
            except Exception as exc:
                logger.exception("Błąd cyklu feed_loop (kontynuuję w tle): %s", exc)
                continue
            if not self._subscriptions:
                continue

            overview_msg = self._overview_payload()
            updates_by_symbol = {sym: (candle, evaluation) for sym, candle, evaluation in updates}
            dead_sockets: set[WebSocket] = set()

            for ws, active_symbol in list(self._subscriptions.items()):
                if not await self._safe_send(ws, overview_msg):
                    dead_sockets.add(ws)
                    continue

                if active_symbol in updates_by_symbol:
                    candle, evaluation = updates_by_symbol[active_symbol]
                    ok = await self._safe_send(
                        ws,
                        {
                            "type": "market_update",
                            "symbol": active_symbol,
                            "feed": self._engine.feed_mode,
                            "timeframe": self._engine.timeframe,
                            "signals_enabled": evaluation.signals_enabled,
                            "htf_bias": evaluation.htf_bias,
                            "candle": candle.to_chart_dict(),
                            "evaluation": evaluation.to_dict(),
                        },
                    )
                    if not ok:
                        dead_sockets.add(ws)
                        continue

                for sig in changed_signals:
                    ok = await self._safe_send(
                        ws,
                        {"type": "signal_event", "signal": sig.to_dict()},
                    )
                    if not ok:
                        dead_sockets.add(ws)
                        break

            self._prune_dead(dead_sockets)

    async def _authenticate_ws(self, ws: WebSocket) -> bool:
        origin = ws.headers.get("origin")
        if origin not in self._settings.allowed_ws_origins:
            await ws.close(code=1008)
            return False

        if len(self._subscriptions) >= self._settings.max_ws_clients:
            await ws.close(code=1008)
            return False

        await ws.accept()

        try:
            auth_msg = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
        except Exception:
            await ws.close(code=1008)
            return False

        if not isinstance(auth_msg, dict) or auth_msg.get("type") != "auth":
            await ws.close(code=1008)
            return False

        if not is_valid_token(auth_msg.get("token"), self._settings.api_token):
            await ws.close(code=1008)
            return False

        return True

    async def _send_initial_state(self, ws: WebSocket, default_symbol: str) -> None:
        await ws.send_json(
            {
                "type": "welcome",
                "version": self._app_version,
                "markets": self._engine.symbols,
                "feed": self._engine.feed_mode,
                "timeframe": self._engine.timeframe,
            }
        )
        await ws.send_json(self._overview_payload())
        await ws.send_json(self._snapshot_payload(default_symbol))
        await ws.send_json(self._signal_log_payload())

    async def _handle_client_message(self, ws: WebSocket, msg: dict[str, Any]) -> None:
        msg_type = msg.get("type")
        if msg_type == "ping":
            await ws.send_json({"type": "pong"})
        elif msg_type == "subscribe":
            sym = str(msg.get("symbol", "")).upper()
            if self._engine.has_symbol(sym):
                self._subscriptions[ws] = sym
                await ws.send_json(self._snapshot_payload(sym))
        elif msg_type == "set_config":
            raw_feed = msg.get("feed")
            raw_tf = msg.get("timeframe")
            new_feed: FeedMode = (
                raw_feed if raw_feed in ("binance", "replay") else self._engine.feed_mode
            )
            new_tf: TimeframeType = (
                raw_tf if raw_tf in ("M5", "M15", "H1") else self._engine.timeframe
            )
            if new_feed != self._engine.feed_mode or new_tf != self._engine.timeframe:
                await self._engine.configure(new_feed, new_tf)
                await self.broadcast_full_state()

    async def handle_websocket(self, ws: WebSocket) -> None:
        if not await self._authenticate_ws(ws):
            return

        default_symbol = self._engine.symbols[0]
        self._subscriptions[ws] = default_symbol

        try:
            await self._send_initial_state(ws, default_symbol)

            while True:
                raw_msg = await ws.receive_text()
                if len(raw_msg) > 4096:
                    await ws.close(code=1009)
                    return

                if raw_msg == "ping":
                    await ws.send_text("pong")
                    continue

                try:
                    msg = json.loads(raw_msg)
                except json.JSONDecodeError:
                    continue

                if isinstance(msg, dict):
                    await self._handle_client_message(ws, msg)
        except WebSocketDisconnect:
            pass
        finally:
            self._subscriptions.pop(ws, None)
