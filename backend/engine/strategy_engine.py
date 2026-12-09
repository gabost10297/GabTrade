import asyncio
import logging
import time
from collections import deque
from pathlib import Path
from typing import Any

from strategies import create_strategy
from strategies.indicators import ema_series

from .binance_feed import BinanceFeed
from .email_notifier import EmailNotifier
from .feed_base import TIMEFRAME_SECONDS, MarketFeed
from .markets import is_in_session, load_market_profiles
from .models import (
    Candle,
    FeedMode,
    MarketProfile,
    SignalLogEntry,
    StrategyEvaluation,
    TimeframeType,
)
from .replay_feed import ReplayFeed
from .signal_tracker import SignalTracker, build_signal_entry, resolve_signal_on_candle

logger = logging.getLogger("gabtrade.engine")

H1_WARMUP_MIN_BARS = 60
H1_EMA200_WARMUP_MIN_BARS = 250
H1_EMA200_MODES = frozenset({"h1_ema200", "h1_ema50_200", "h1_ema20_50_200"})


class StrategyEngine:
    """Orkiestruje feedy rynkowe, bufor świec, ewaluację strategii i dziennik sygnałów."""

    def __init__(
        self,
        config_path: Path,
        feed_mode: FeedMode = "binance",
        timeframe: TimeframeType = "M15",
        replay_interval_sec: float = 1.5,
        binance_poll_sec: float = 3.0,
        history_size: int = 500,
        warmup_bars: int = 250,
        signal_log_size: int = 50,
        break_even_r: float | None = None,
        email_notifier: EmailNotifier | None = None,
    ) -> None:
        self._profiles: dict[str, MarketProfile] = load_market_profiles(config_path)
        self._strategy = create_strategy("PullbackStrategy")
        self._history_size = history_size
        self._warmup_bars = warmup_bars
        self._replay_interval_sec = replay_interval_sec
        self._binance_poll_sec = binance_poll_sec
        self._break_even_r = break_even_r
        self._email_notifier = email_notifier

        self._feed_mode: FeedMode = feed_mode
        self._timeframe: TimeframeType = timeframe
        self._feed: MarketFeed = self._build_feed(feed_mode, timeframe)
        self._lock = asyncio.Lock()

        self._candles: dict[str, deque[Candle]] = {
            sym: deque(maxlen=history_size) for sym in self._profiles
        }
        h1_history_size = max(history_size, H1_EMA200_WARMUP_MIN_BARS + 50)
        self._h1_candles: dict[str, deque[Candle]] = {
            sym: deque(maxlen=h1_history_size) for sym in self._profiles
        }
        self._current_htf_bias: dict[str, str | None] = {
            sym: None for sym in self._profiles
        }
        self._evaluations: dict[str, StrategyEvaluation] = {}
        self._signal_log_size = signal_log_size
        self._trackers: dict[str, SignalTracker] = {}
        for profile in self._profiles.values():
            for sub in profile.signal_profiles():
                self._trackers[self._tracker_key(sub)] = SignalTracker(
                    max_entries=signal_log_size,
                    break_even_r=break_even_r,
                    eod_close_utc=sub.eod_close_utc,
                )
        self._last_evaluated_closed_time: dict[str, int] = {
            sym: 0 for sym in self._profiles
        }

    @staticmethod
    def _tracker_key(profile: MarketProfile) -> str:
        return f"{profile.symbol}:{profile.profile_id}" if profile.profile_id else profile.symbol

    def _required_h1_warmup_bars(self, profile: MarketProfile) -> int:
        modes = [sub.htf_filter for sub in (profile, *profile.signal_profiles())]
        if any(mode in H1_EMA200_MODES for mode in modes):
            return max(self._warmup_bars, H1_EMA200_WARMUP_MIN_BARS)
        if any(mode != "off" for mode in modes):
            return max(self._warmup_bars, H1_WARMUP_MIN_BARS + 20)
        return 0

    def _build_feed(self, feed_mode: FeedMode, timeframe: TimeframeType) -> MarketFeed:
        if feed_mode == "binance":
            return BinanceFeed(
                profiles=self._profiles,
                timeframe=timeframe,
                poll_interval_sec=self._binance_poll_sec,
            )
        return ReplayFeed(
            symbols=list(self._profiles.keys()),
            timeframe=timeframe,
            poll_interval_sec=self._replay_interval_sec,
        )

    @property
    def symbols(self) -> list[str]:
        return list(self._profiles.keys())

    @property
    def feed_mode(self) -> FeedMode:
        return self._feed_mode

    @property
    def mode(self) -> str:
        return "live" if self._feed_mode == "binance" else "replay"

    @property
    def timeframe(self) -> TimeframeType:
        return self._timeframe

    @property
    def poll_interval_sec(self) -> float:
        return self._feed.poll_interval_sec

    def has_symbol(self, symbol: str) -> bool:
        return symbol in self._profiles

    def _is_in_session(self, profile: MarketProfile, unix_sec: int) -> bool:
        # W trybie replay wyłączamy filtr sesji, żeby móc testować sygnały o każdej porze
        if self._feed_mode == "replay":
            return True
        return is_in_session(profile, unix_sec)

    async def _fetch_h1_initial(self, sym: str, count: int) -> list[Candle]:
        try:
            return await self._feed.fetch_initial_history(  # type: ignore[call-arg]
                sym, count=count, timeframe="H1"
            )
        except TypeError:
            return []

    async def _fetch_h1_latest(self, sym: str) -> list[Candle]:
        try:
            return await self._feed.fetch_latest(sym, timeframe="H1")  # type: ignore[call-arg]
        except TypeError:
            return []

    def _merge_closed_h1_candles(self, sym: str, candles: list[Candle]) -> None:
        dq = self._h1_candles[sym]
        existing = {c.time: c for c in dq}
        for candle in candles:
            if candle.is_closed:
                existing[candle.time] = candle
        dq.clear()
        max_len = dq.maxlen or self._history_size
        for ts in sorted(existing)[-max_len:]:
            dq.append(existing[ts])

    def _compute_htf_bias(
        self,
        sym: str,
        profile: MarketProfile,
        *,
        as_of_close_time: int | None = None,
    ) -> str | None:
        if profile.htf_filter == "off":
            return None

        h1_sec = TIMEFRAME_SECONDS["H1"]
        closed_h1 = list(self._h1_candles.get(sym, ()))
        if as_of_close_time is not None:
            closed_h1 = [c for c in closed_h1 if (c.time + h1_sec) <= as_of_close_time]

        if profile.htf_filter in H1_EMA200_MODES:
            if len(closed_h1) < 200:
                return "NEUTRAL"
        elif len(closed_h1) < 50:
            return "NEUTRAL"

        closes = [c.close for c in closed_h1]
        if profile.htf_filter == "h1_ema20_50":
            ema20 = ema_series(closes, 20)[-1]
            ema50 = ema_series(closes, 50)[-1]
            return "UP" if ema20 > ema50 else ("DOWN" if ema20 < ema50 else "NEUTRAL")

        if profile.htf_filter == "h1_ema50":
            ema50 = ema_series(closes, 50)[-1]
            last_close = closes[-1]
            return "UP" if last_close > ema50 else ("DOWN" if last_close < ema50 else "NEUTRAL")

        if profile.htf_filter == "h1_ema200":
            ema200 = ema_series(closes, 200)[-1]
            last_close = closes[-1]
            return "UP" if last_close > ema200 else ("DOWN" if last_close < ema200 else "NEUTRAL")

        if profile.htf_filter == "h1_ema50_200":
            ema50 = ema_series(closes, 50)[-1]
            ema200 = ema_series(closes, 200)[-1]
            return "UP" if ema50 > ema200 else ("DOWN" if ema50 < ema200 else "NEUTRAL")

        if profile.htf_filter == "h1_ema20_50_200":
            ema20 = ema_series(closes, 20)[-1]
            ema50 = ema_series(closes, 50)[-1]
            ema200 = ema_series(closes, 200)[-1]
            last_close = closes[-1]
            if ema20 > ema50 and last_close > ema200:
                return "UP"
            if ema20 < ema50 and last_close < ema200:
                return "DOWN"
            return "NEUTRAL"

        return None

    @staticmethod
    def _apply_signals_guard(
        evaluation: StrategyEvaluation, profile: MarketProfile
    ) -> StrategyEvaluation:
        evaluation.signals_enabled = profile.signals_enabled
        if not profile.signals_enabled and evaluation.signal != "WAIT":
            evaluation.signal = "WAIT"
            evaluation.confidence = 0.0
            evaluation.entry = None
            evaluation.stop_loss = None
            evaluation.take_profit = None
            evaluation.overlays["price_lines"] = []
            evaluation.reason = f"{evaluation.reason} (sygnały wyłączone)"
        return evaluation

    async def _fetch_initial_histories(
        self, feed_mode: FeedMode, timeframe: TimeframeType
    ) -> tuple[dict[str, list[Candle]], dict[str, list[Candle]]]:
        histories: dict[str, list[Candle]] = {}
        failed_binance = False

        for sym in self._profiles:
            try:
                histories[sym] = await self._feed.fetch_initial_history(
                    sym, count=self._warmup_bars
                )
            except Exception as exc:
                logger.error("Błąd inicjalizacji feedu %s dla %s: %s", feed_mode, sym, exc)
                histories[sym] = []
                if feed_mode == "binance":
                    failed_binance = True

        # Automatyczny fallback na replay, jeśli brak sieci przy starcie w trybie binance
        if failed_binance and not any(histories.values()):
            logger.warning("Brak odpowiedzi z Binance — przełączam tymczasowo na tryb replay")
            self._feed_mode = "replay"
            self._feed = self._build_feed("replay", timeframe)
            for sym in self._profiles:
                histories[sym] = await self._feed.fetch_initial_history(
                    sym, count=self._warmup_bars
                )

        h1_histories: dict[str, list[Candle]] = {}
        for sym, profile in self._profiles.items():
            h1_count = self._required_h1_warmup_bars(profile)
            if h1_count <= 0:
                h1_histories[sym] = []
                continue
            if self._timeframe == "H1" and len(histories[sym]) >= h1_count:
                h1_histories[sym] = list(histories[sym])
                continue
            try:
                h1_histories[sym] = await self._fetch_h1_initial(sym, count=h1_count)
            except Exception as exc:
                logger.warning("Błąd inicjalizacji H1 dla %s: %s", sym, exc)
                h1_histories[sym] = []

        return histories, h1_histories

    def _warmup_symbol(
        self,
        sym: str,
        profile: MarketProfile,
        initial: list[Candle],
        h1_initial: list[Candle] | None = None,
    ) -> dict[str, list[SignalLogEntry]]:
        self._candles[sym].clear()
        self._h1_candles[sym].clear()
        if h1_initial:
            self._merge_closed_h1_candles(sym, h1_initial)

        subprofiles = profile.signal_profiles()
        by_tracker: dict[str, list[SignalLogEntry]] = {
            self._tracker_key(sub): [] for sub in subprofiles
        }

        if not initial:
            self._last_evaluated_closed_time[sym] = 0
            return by_tracker

        self._candles[sym].extend(initial)
        start_idx = min(50, len(initial))
        last_closed_time = 0
        tf_sec = TIMEFRAME_SECONDS[self._timeframe]

        for idx in range(start_idx, len(initial) + 1):
            current = initial[idx - 1]
            for sub in subprofiles:
                if not sub.signals_enabled:
                    continue
                tkey = self._tracker_key(sub)
                for open_sig in by_tracker[tkey]:
                    resolve_signal_on_candle(
                        open_sig,
                        current,
                        sub.digits,
                        break_even_r=self._break_even_r,
                        eod_close_utc=sub.eod_close_utc,
                    )

            if not current.is_closed:
                continue

            last_closed_time = current.time
            for sub in subprofiles:
                if not sub.signals_enabled:
                    continue
                tkey = self._tracker_key(sub)
                sub_signals = by_tracker[tkey]
                has_open = any(s.outcome == "OPEN" for s in sub_signals)
                htf_bias = self._compute_htf_bias(
                    sym, sub, as_of_close_time=current.time + tf_sec
                )
                ev = self._strategy.evaluate(
                    initial[:idx],
                    sub,
                    is_closed=True,
                    in_session=self._is_in_session(sub, current.time),
                    has_open_position=has_open,
                    htf_bias=htf_bias,
                    sl_atr_mult=sub.sl_atr_mult,
                )
                ev.profile_id = sub.profile_id
                ev.profile_label = sub.profile_label
                ev.eod_close_utc = sub.eod_close_utc
                entry = build_signal_entry(ev)
                if entry is not None and not has_open:
                    sub_signals.append(entry)

        self._last_evaluated_closed_time[sym] = last_closed_time
        return by_tracker

    def _evaluate_display(self, sym: str, profile: MarketProfile) -> StrategyEvaluation | None:
        candles_list = list(self._candles[sym])
        htf_bias = self._compute_htf_bias(sym, profile)
        self._current_htf_bias[sym] = htf_bias
        if not candles_list:
            return None
        last = candles_list[-1]
        subprofiles = profile.signal_profiles()
        active_tracker: SignalTracker | None = None
        for sub in reversed(subprofiles):
            if sub.signals_enabled:
                tr = self._trackers[self._tracker_key(sub)]
                if tr.get_open_signal(sym) is not None:
                    active_tracker = tr
                    break

        has_open = active_tracker is not None
        ev = self._strategy.evaluate(
            candles_list,
            profile,
            is_closed=last.is_closed,
            in_session=self._is_in_session(profile, last.time),
            has_open_position=has_open,
            htf_bias=htf_bias,
            sl_atr_mult=profile.sl_atr_mult,
        )
        ev = self._apply_signals_guard(ev, profile)
        if not profile.signals_enabled or active_tracker is None:
            return ev
        return active_tracker.attach_active_position_overlays(ev)

    async def initialize(self) -> None:
        await self.configure(self._feed_mode, self._timeframe)

    async def configure(self, feed_mode: FeedMode, timeframe: TimeframeType) -> None:
        async with self._lock:
            self._feed_mode = feed_mode
            self._timeframe = timeframe
            self._feed = self._build_feed(feed_mode, timeframe)

            histories, h1_histories = await self._fetch_initial_histories(feed_mode, timeframe)

            for tracker in self._trackers.values():
                tracker.clear()
            self._evaluations.clear()

            for sym, profile in self._profiles.items():
                warmup_by_tracker = self._warmup_symbol(
                    sym, profile, histories[sym], h1_histories[sym]
                )
                for tkey, entries in warmup_by_tracker.items():
                    self._trackers[tkey].extend_sorted(entries)

            for sym, profile in self._profiles.items():
                ev = self._evaluate_display(sym, profile)
                if ev is not None:
                    self._evaluations[sym] = ev

                req_h1 = self._required_h1_warmup_bars(profile)
                if req_h1 > 0:
                    loaded_h1 = len(self._h1_candles[sym])
                    logger.info(
                        "Rozgrzewka H1 %s: %d/%d świec zamkniętych | htf=%s | bias=%s",
                        sym,
                        loaded_h1,
                        req_h1,
                        profile.htf_filter,
                        self._current_htf_bias.get(sym),
                    )
                subprofiles = profile.signal_profiles()
                if len(subprofiles) > 1 or any(sub.profile_id for sub in subprofiles):
                    summary = ", ".join(
                        f"{sub.profile_id or sub.symbol}(RR={sub.risk_reward}, end={sub.session_end}, eod={sub.eod_close_utc or 'OFF'})"
                        for sub in subprofiles
                    )
                    logger.info("Aktywne profile %s: %s", sym, summary)

    async def _refresh_h1_if_needed(
        self, sym: str, profile: MarketProfile, base_candles: list[Candle]
    ) -> None:
        if profile.htf_filter == "off":
            return
        if self._timeframe == "H1":
            self._merge_closed_h1_candles(sym, base_candles)
            return

        h1_sec = TIMEFRAME_SECONDS["H1"]
        tf_sec = TIMEFRAME_SECONDS[self._timeframe]
        ref_time = int(time.time())
        if base_candles:
            ref_time = max(ref_time, max(c.time + tf_sec for c in base_candles))

        h1_dq = self._h1_candles[sym]
        if not h1_dq:
            h1_count = self._required_h1_warmup_bars(profile)
            try:
                fetched = await self._fetch_h1_initial(sym, count=h1_count)
                self._merge_closed_h1_candles(sym, fetched)
            except Exception as exc:
                logger.warning("Błąd odświeżenia historii H1 dla %s: %s", sym, exc)
            return

        next_h1_close = h1_dq[-1].time + (2 * h1_sec)
        if ref_time < next_h1_close:
            return

        try:
            hours_missed = max(3, int((ref_time - h1_dq[-1].time) // h1_sec) + 1)
            if hours_missed <= 3:
                fetched = await self._fetch_h1_latest(sym)
            else:
                fetched = await self._fetch_h1_initial(sym, count=min(500, hours_missed))
            self._merge_closed_h1_candles(sym, fetched)
        except Exception as exc:
            logger.warning("Błąd aktualizacji H1 dla %s: %s", sym, exc)

    async def step_all(
        self,
    ) -> tuple[list[tuple[str, Candle, StrategyEvaluation]], list[SignalLogEntry]]:
        pending_open_emails: list[
            tuple[SignalLogEntry, MarketProfile, str | None, TimeframeType]
        ] = []
        pending_close_emails: list[
            tuple[SignalLogEntry, MarketProfile, TimeframeType]
        ] = []

        async with self._lock:
            updates: list[tuple[str, Candle, StrategyEvaluation]] = []
            changed_signals: list[SignalLogEntry] = []

            fetched = await asyncio.gather(
                *(self._feed.fetch_latest(sym) for sym in self._profiles),
                return_exceptions=True,
            )

            tf_sec = TIMEFRAME_SECONDS[self._timeframe]
            is_live_mode = self.mode == "live"

            for sym, result in zip(self._profiles, fetched):
                if isinstance(result, Exception) or not result:
                    continue

                profile = self._profiles[sym]
                subprofiles = profile.signal_profiles()
                await self._refresh_h1_if_needed(sym, profile, result)
                dq = self._candles[sym]

                for candle in result:
                    if dq and candle.time < dq[-1].time:
                        continue

                    if dq and candle.time == dq[-1].time:
                        dq[-1] = candle
                    else:
                        dq.append(candle)

                    for sub in subprofiles:
                        if not sub.signals_enabled:
                            continue
                        sub_tracker = self._trackers[self._tracker_key(sub)]
                        resolved = sub_tracker.resolve_open_signals(
                            sym, candle, sub.digits
                        )
                        changed_signals.extend(resolved)
                        if is_live_mode and self._email_notifier is not None:
                            for closed_sig in resolved:
                                if closed_sig.outcome in ("WIN", "LOSS"):
                                    pending_close_emails.append(
                                        (closed_sig, sub, self._timeframe)
                                    )

                    # Ewaluacja nowych sygnałów WYŁĄCZNIE raz — w chwili zamknięcia świecy
                    if (
                        candle.is_closed
                        and candle.time > self._last_evaluated_closed_time[sym]
                    ):
                        self._last_evaluated_closed_time[sym] = candle.time
                        for sub in subprofiles:
                            if not sub.signals_enabled:
                                continue
                            sub_tracker = self._trackers[self._tracker_key(sub)]
                            htf_bias = self._compute_htf_bias(
                                sym, sub, as_of_close_time=candle.time + tf_sec
                            )
                            closed_eval = self._strategy.evaluate(
                                list(dq),
                                sub,
                                is_closed=True,
                                in_session=self._is_in_session(sub, candle.time),
                                has_open_position=sub_tracker.get_open_signal(sym) is not None,
                                htf_bias=htf_bias,
                                sl_atr_mult=sub.sl_atr_mult,
                            )
                            closed_eval.profile_id = sub.profile_id
                            closed_eval.profile_label = sub.profile_label
                            closed_eval.eod_close_utc = sub.eod_close_utc
                            recorded = sub_tracker.record(closed_eval)
                            if recorded is not None:
                                changed_signals.append(recorded)
                                if is_live_mode and self._email_notifier is not None:
                                    pending_open_emails.append(
                                        (recorded, sub, htf_bias, self._timeframe)
                                    )

                if not dq:
                    continue

                display_eval = self._evaluate_display(sym, profile)
                if display_eval is not None:
                    self._evaluations[sym] = display_eval
                    updates.append((sym, dq[-1], display_eval))

        if self._email_notifier is not None and self.mode == "live":
            if pending_open_emails:
                await self._email_notifier.notify_signal_batch(pending_open_emails)
            for closed_sig, profile, tf in pending_close_emails:
                await self._email_notifier.notify_close(closed_sig, profile, tf)

        return updates, changed_signals

    def get_snapshot(self, symbol: str) -> dict[str, Any]:
        if symbol not in self._profiles:
            raise KeyError(f"Nieznany symbol: {symbol}")
        profile = self._profiles[symbol]
        candles_list = list(self._candles[symbol])
        indicators = self._strategy.build_indicator_history(candles_list, profile.digits)
        evaluation = self._evaluations.get(symbol)
        htf_bias = (
            evaluation.htf_bias
            if evaluation is not None
            else self._current_htf_bias.get(symbol)
        )
        return {
            "symbol": symbol,
            "feed": self._feed_mode,
            "timeframe": self._timeframe,
            "signals_enabled": profile.signals_enabled,
            "htf_bias": htf_bias,
            "candles": [c.to_chart_dict() for c in candles_list],
            "indicators": indicators,
            "evaluation": evaluation.to_dict() if evaluation else None,
        }

    def get_overview(self) -> dict[str, dict[str, Any]]:
        return {sym: ev.to_dict() for sym, ev in self._evaluations.items()}

    def get_signal_log(self, limit: int = 30) -> list[dict[str, Any]]:
        all_entries: list[SignalLogEntry] = []
        for tracker in self._trackers.values():
            all_entries.extend(tracker.get_entries())
        ordered = sorted(
            all_entries,
            key=lambda item: (item.time, item.symbol, item.profile_id or ""),
            reverse=True,
        )
        return [item.to_dict() for item in ordered[:limit]]
