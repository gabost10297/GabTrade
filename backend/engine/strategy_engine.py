import asyncio
import logging
import time
from collections import deque
from pathlib import Path
from typing import Any

from strategies import create_strategy
from strategies.indicators import ema_series

from .binance_feed import BinanceFeed
from .candle_store import CandleStore
from .email_notifier import EmailNotifier
from .feed_base import TIMEFRAME_SECONDS, MarketFeed
from .markets import is_in_session, load_market_profiles
from .models import (
    Candle,
    MarketProfile,
    SignalLogEntry,
    StrategyEvaluation,
    TimeframeType,
)
from .signal_tracker import SignalTracker, build_signal_entry, resolve_signal_on_candle

logger = logging.getLogger("gabtrade.engine")

H1_WARMUP_MIN_BARS = 60
H1_EMA200_WARMUP_MIN_BARS = 250
H1_EMA200_MODES = frozenset({"h1_ema200", "h1_ema50_200", "h1_ema20_50_200"})
PRUNE_INTERVAL_SEC = 21_600  # Co 6 godzin w tle


class StrategyEngine:
    """Orkiestruje feedy rynkowe, bufor świec, ewaluację strategii i dziennik sygnałów."""

    def __init__(
        self,
        config_path: Path,
        timeframe: TimeframeType = "M15",
        binance_poll_sec: float = 3.0,
        history_size: int = 500,
        warmup_bars: int = 250,
        signal_log_size: int = 50,
        break_even_r: float | None = None,
        email_notifier: EmailNotifier | None = None,
        store: CandleStore | None = None,
        db_path: Path | str | None = None,
        startup_retry_delays: tuple[float, ...] = (1.0, 2.0, 4.0),
    ) -> None:
        self._profiles: dict[str, MarketProfile] = load_market_profiles(config_path)
        self._strategy = create_strategy("PullbackStrategy")
        self._history_size = history_size
        self._warmup_bars = warmup_bars
        self._binance_poll_sec = binance_poll_sec
        self._break_even_r = break_even_r
        self._email_notifier = email_notifier
        self._startup_retry_delays = startup_retry_delays
        if store is not None:
            self._store: CandleStore | None = store
            self._owns_store = False
        elif db_path is not None:
            self._store = CandleStore(db_path=db_path)
            self._owns_store = True
        else:
            self._store = None
            self._owns_store = False
        self._last_poll_wall_time: float = 0.0
        self._last_prune_wall_time: float = 0.0

        self._timeframe: TimeframeType = timeframe
        self._feed: MarketFeed = self._build_feed(timeframe)
        self._lock = asyncio.Lock()
        self._pending_initial_sync: set[str] = set()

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

    def _tracker_key_for_entry(self, entry: SignalLogEntry) -> str | None:
        if entry.profile_id:
            candidate = f"{entry.symbol}:{entry.profile_id}"
            if candidate in self._trackers:
                return candidate
        if entry.symbol in self._trackers:
            return entry.symbol
        profile = self._profiles.get(entry.symbol)
        if profile is None:
            return None
        subprofiles = profile.signal_profiles()
        if len(subprofiles) == 1:
            return self._tracker_key(subprofiles[0])
        return None

    def _active_store(self) -> CandleStore | None:
        return self._store

    def close(self) -> None:
        if self._owns_store and self._store is not None:
            self._store.close()
            self._owns_store = False

    def _required_h1_warmup_bars(self, profile: MarketProfile) -> int:
        modes = [sub.htf_filter for sub in (profile, *profile.signal_profiles())]
        if any(mode in H1_EMA200_MODES for mode in modes):
            return max(self._warmup_bars, H1_EMA200_WARMUP_MIN_BARS)
        if any(mode != "off" for mode in modes):
            return max(self._warmup_bars, H1_WARMUP_MIN_BARS + 20)
        return 0

    def _build_feed(self, timeframe: TimeframeType) -> MarketFeed:
        return BinanceFeed(
            profiles=self._profiles,
            timeframe=timeframe,
            poll_interval_sec=self._binance_poll_sec,
        )

    @property
    def symbols(self) -> list[str]:
        return list(self._profiles.keys())

    @property
    def mode(self) -> str:
        return "live"

    @property
    def timeframe(self) -> TimeframeType:
        return self._timeframe

    @property
    def poll_interval_sec(self) -> float:
        return self._feed.poll_interval_sec

    def has_symbol(self, symbol: str) -> bool:
        return symbol in self._profiles

    def _is_in_session(self, profile: MarketProfile, unix_sec: int) -> bool:
        return is_in_session(profile, unix_sec)

    async def _fetch_tf_initial(
        self, sym: str, tf: TimeframeType, count: int
    ) -> list[Candle]:
        try:
            return await self._feed.fetch_initial_history(  # type: ignore[call-arg]
                sym, count=count, timeframe=tf
            )
        except TypeError:
            if tf == self._timeframe:
                return await self._feed.fetch_initial_history(sym, count=count)
            return []

    async def _fetch_h1_initial(self, sym: str, count: int) -> list[Candle]:
        return await self._fetch_tf_initial(sym, "H1", count)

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

    async def _fetch_initial_with_backoff(
        self, sym: str, count: int, tf: TimeframeType | None = None
    ) -> list[Candle]:
        target_tf = tf or self._timeframe
        last_exc: Exception | None = None
        attempts = (0.0, *self._startup_retry_delays)
        for idx, delay in enumerate(attempts):
            if delay > 0.0:
                logger.warning(
                    "Ponawiam pobranie historii %s (%s) za %.1fs (próba %d/%d)...",
                    sym,
                    target_tf,
                    delay,
                    idx + 1,
                    len(attempts),
                )
                await asyncio.sleep(delay)
            try:
                bars = await self._fetch_tf_initial(sym, target_tf, count=count)
                if bars:
                    return bars
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "Błąd inicjalizacji feedu dla %s (%s): %s",
                    sym,
                    target_tf,
                    exc,
                )
        if last_exc is not None:
            logger.error(
                "Nie udało się pobrać historii początkowej %s (%s) przy starcie (%s) — praca na buforze lokalnym do czasu odzyskania sieci",
                sym,
                target_tf,
                last_exc,
            )
        return []

    async def _fetch_initial_histories(
        self, timeframe: TimeframeType
    ) -> tuple[dict[str, list[Candle]], dict[str, list[Candle]]]:
        histories: dict[str, list[Candle]] = {}

        for sym in self._profiles:
            bars = await self._fetch_initial_with_backoff(
                sym, count=self._warmup_bars, tf=timeframe
            )
            histories[sym] = bars
            if not bars:
                self._pending_initial_sync.add(sym)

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

    @staticmethod
    def _configured_profile_risk_rewards(profile: MarketProfile) -> list[float]:
        subprofiles = profile.signal_profiles()
        enabled_subs = [sub for sub in subprofiles if sub.signals_enabled]
        source = enabled_subs if enabled_subs else list(subprofiles)
        unique_rrs: list[float] = []
        for sub in source:
            if sub.risk_reward not in unique_rrs:
                unique_rrs.append(sub.risk_reward)
        return unique_rrs

    def _evaluate_display(self, sym: str, profile: MarketProfile) -> StrategyEvaluation | None:
        candles_list = list(self._candles[sym])
        htf_bias = self._compute_htf_bias(sym, profile)
        self._current_htf_bias[sym] = htf_bias
        if not candles_list:
            return None
        last = candles_list[-1]
        subprofiles = profile.signal_profiles()
        configured_rrs = self._configured_profile_risk_rewards(profile)

        open_signals: list[SignalLogEntry] = []
        active_tracker: SignalTracker | None = None
        for sub in subprofiles:
            if sub.signals_enabled:
                tr = self._trackers[self._tracker_key(sub)]
                open_sig = tr.get_open_signal(sym)
                if open_sig is not None:
                    open_signals.append(open_sig)
                    active_tracker = tr

        has_open = active_tracker is not None
        in_session = self._is_in_session(profile, last.time)
        ev = self._strategy.evaluate(
            candles_list,
            profile,
            is_closed=last.is_closed,
            in_session=in_session,
            has_open_position=has_open,
            htf_bias=htf_bias,
            sl_atr_mult=profile.sl_atr_mult,
        )
        ev.profile_risk_rewards = list(configured_rrs)
        ev = self._apply_signals_guard(ev, profile)

        if open_signals:
            active_rrs: list[float] = []
            for open_sig in open_signals:
                if open_sig.risk_reward not in active_rrs:
                    active_rrs.append(open_sig.risk_reward)
            ev.active_risk_rewards = active_rrs
        elif ev.signal in ("BUY", "SELL"):
            if len(subprofiles) > 1:
                matched_rrs: list[float] = []
                for sub in subprofiles:
                    if not sub.signals_enabled:
                        continue
                    sub_ev = self._strategy.evaluate(
                        candles_list,
                        sub,
                        is_closed=last.is_closed,
                        in_session=self._is_in_session(sub, last.time),
                        has_open_position=False,
                        htf_bias=self._compute_htf_bias(sym, sub),
                        sl_atr_mult=sub.sl_atr_mult,
                    )
                    if sub_ev.signal == ev.signal and sub.risk_reward not in matched_rrs:
                        matched_rrs.append(sub.risk_reward)
                ev.active_risk_rewards = matched_rrs or [ev.risk_reward]
            else:
                ev.active_risk_rewards = [ev.risk_reward]

        if not profile.signals_enabled or active_tracker is None:
            return ev
        return active_tracker.attach_active_position_overlays(ev)

    async def _fetch_candles_range_safe(
        self,
        sym: str,
        tf: TimeframeType,
        start_sec: int,
        end_sec: int,
    ) -> list[Candle]:
        if start_sec > end_sec:
            return []
        fetch_range = getattr(self._feed, "fetch_history_range", None)
        if callable(fetch_range):
            try:
                return await fetch_range(sym, start_sec, end_sec, timeframe=tf)
            except TypeError:
                return await fetch_range(sym, start_sec, end_sec)
            except Exception as exc:
                logger.warning("Błąd pobierania zakresu %s (%s): %s", sym, tf, exc)
                return []

        tf_sec = TIMEFRAME_SECONDS[tf]
        bars_needed = max(60, int((end_sec - start_sec) // tf_sec) + 5)
        try:
            if tf != self._timeframe:
                fetched = await self._fetch_tf_initial(sym, tf, count=bars_needed)
            else:
                fetched = await self._feed.fetch_initial_history(sym, count=bars_needed)
        except Exception as exc:
            logger.warning("Błąd fallback pobierania historii %s (%s): %s", sym, tf, exc)
            return []
        return [c for c in fetched if c.is_closed and start_sec <= c.time <= end_sec]

    def _load_persisted_signals_into_trackers(
        self, store: CandleStore
    ) -> tuple[list[SignalLogEntry], list[SignalLogEntry]]:
        open_signals = store.load_open_tracked_signals()
        closed_signals = store.load_recent_closed_tracked_signals(
            limit=self._signal_log_size
        )
        grouped: dict[str, list[SignalLogEntry]] = {}
        for entry in [*closed_signals, *open_signals]:
            tkey = self._tracker_key_for_entry(entry)
            if tkey is not None:
                grouped.setdefault(tkey, []).append(entry)

        for tkey, items in grouped.items():
            self._trackers[tkey].extend_sorted(items)

        logger.info(
            "Wczytano z SQLite: %d pozycji OPEN oraz %d zamkniętych transakcji do Dziennika Sygnałów",
            len(open_signals),
            len(closed_signals),
        )
        return open_signals, closed_signals

    async def _sync_symbol_candles_with_store(
        self,
        store: CandleStore,
        sym: str,
        profile: MarketProfile,
        timeframe: TimeframeType,
        oldest_open_ts: int | None,
    ) -> None:
        tf_sec = TIMEFRAME_SECONDS[timeframe]
        now_sec = int(time.time())
        latest_bars: list[Candle] = []
        try:
            latest_bars = await self._feed.fetch_latest(sym)
        except Exception as exc:
            logger.warning("Błąd fetch_latest podczas startu dla %s: %s", sym, exc)

        closed_latest = [c for c in latest_bars if c.is_closed]
        feed_end_sec = (
            max(c.time for c in closed_latest)
            if closed_latest
            else ((now_sec // tf_sec) * tf_sec)
        )

        min_ts, max_ts, count = store.get_bounds(sym, timeframe)
        if count == 0 or max_ts is None or count < self._warmup_bars:
            init_count = max(self._warmup_bars, self._history_size)
            init_bars = await self._fetch_initial_with_backoff(
                sym, count=init_count, tf=timeframe
            )
            closed_init = [c for c in init_bars if c.is_closed]
            if closed_init:
                store.upsert_candles(sym, timeframe, closed_init)
                if oldest_open_ts is not None:
                    earliest_init = min(c.time for c in closed_init)
                    if oldest_open_ts < earliest_init:
                        backfill = await self._fetch_candles_range_safe(
                            sym, timeframe, oldest_open_ts, earliest_init - tf_sec
                        )
                        store.upsert_candles(sym, timeframe, backfill)
                self._pending_initial_sync.discard(sym)
            else:
                self._pending_initial_sync.add(sym)
        else:
            if oldest_open_ts is not None and min_ts is not None and oldest_open_ts < min_ts:
                backfill = await self._fetch_candles_range_safe(
                    sym, timeframe, oldest_open_ts, min_ts - tf_sec
                )
                store.upsert_candles(sym, timeframe, backfill)
            if feed_end_sec > max_ts:
                gap_bars = await self._fetch_candles_range_safe(
                    sym, timeframe, max_ts + tf_sec, feed_end_sec
                )
                store.upsert_candles(sym, timeframe, gap_bars)
                if not gap_bars and not latest_bars:
                    self._pending_initial_sync.add(sym)
            if not latest_bars:
                logger.warning(
                    "Binance REST chwilowo niedostępny dla %s (%s) — korzystam z bufora SQLite (%d świec) i ponowię w tle",
                    sym,
                    timeframe,
                    count,
                )
                self._pending_initial_sync.add(sym)
            else:
                self._pending_initial_sync.discard(sym)

        if closed_latest:
            store.upsert_candles(sym, timeframe, closed_latest)

        loaded = store.load_candles(sym, timeframe, limit=self._history_size)
        self._candles[sym].clear()
        self._candles[sym].extend(loaded)

        forming = [c for c in latest_bars if not c.is_closed]
        if forming:
            last_forming = forming[-1]
            if not self._candles[sym] or last_forming.time > self._candles[sym][-1].time:
                self._candles[sym].append(last_forming)
            elif last_forming.time == self._candles[sym][-1].time:
                self._candles[sym][-1] = last_forming

        closed_in_buf = [c.time for c in self._candles[sym] if c.is_closed]
        self._last_evaluated_closed_time[sym] = max(closed_in_buf) if closed_in_buf else 0

        # Synchronizacja H1 pod wskaźniki HTF
        self._h1_candles[sym].clear()
        req_h1 = self._required_h1_warmup_bars(profile)
        if req_h1 <= 0:
            return
        if timeframe == "H1":
            self._merge_closed_h1_candles(sym, list(self._candles[sym]))
            return

        h1_sec = TIMEFRAME_SECONDS["H1"]
        latest_h1: list[Candle] = []
        try:
            latest_h1 = await self._fetch_h1_latest(sym)
        except Exception as exc:
            logger.warning("Błąd odświeżenia H1 przy starcie dla %s: %s", sym, exc)
        closed_h1_latest = [c for c in latest_h1 if c.is_closed]
        h1_end_sec = (
            max(c.time for c in closed_h1_latest)
            if closed_h1_latest
            else max(feed_end_sec, (now_sec // h1_sec) * h1_sec)
        )

        _, h1_max, h1_count = store.get_bounds(sym, "H1")
        if h1_count == 0 or h1_max is None or h1_count < req_h1:
            try:
                h1_init = await self._fetch_h1_initial(sym, count=req_h1)
                store.upsert_candles(sym, "H1", [c for c in h1_init if c.is_closed])
            except Exception as exc:
                logger.warning("Błąd inicjalizacji H1 dla %s: %s", sym, exc)
        elif h1_end_sec > h1_max:
            h1_gap = await self._fetch_candles_range_safe(
                sym, "H1", h1_max + h1_sec, h1_end_sec
            )
            store.upsert_candles(sym, "H1", h1_gap)

        if closed_h1_latest:
            store.upsert_candles(sym, "H1", closed_h1_latest)

        h1_limit = max(self._history_size, H1_EMA200_WARMUP_MIN_BARS + 50)
        h1_loaded = store.load_candles(sym, "H1", limit=h1_limit)
        self._merge_closed_h1_candles(sym, h1_loaded)

    def _resolve_open_positions_on_gap(
        self,
        store: CandleStore,
        sym: str,
        profile: MarketProfile,
        timeframe: TimeframeType,
        candles_by_time: list[Candle] | None = None,
    ) -> tuple[list[SignalLogEntry], list[tuple[SignalLogEntry, MarketProfile, TimeframeType]]]:
        resolved_entries: list[SignalLogEntry] = []
        close_emails: list[tuple[SignalLogEntry, MarketProfile, TimeframeType]] = []

        for sub in profile.signal_profiles():
            if not sub.signals_enabled:
                continue
            tkey = self._tracker_key(sub)
            open_sig = self._trackers[tkey].get_open_signal(sym)
            if open_sig is None:
                continue

            if candles_by_time is not None:
                gap_candles = [
                    c for c in candles_by_time if c.is_closed and c.time > open_sig.time
                ]
            else:
                gap_candles = store.load_candles(
                    sym, timeframe, start_time=open_sig.time + 1
                )

            closed_during_gap = False
            for candle in gap_candles:
                was_be = open_sig.is_breakeven
                if resolve_signal_on_candle(
                    open_sig,
                    candle,
                    sub.digits,
                    break_even_r=self._break_even_r,
                    eod_close_utc=sub.eod_close_utc,
                ):
                    store.upsert_tracked_signal(open_sig)
                    resolved_entries.append(open_sig)
                    close_emails.append((open_sig, sub, timeframe))
                    closed_during_gap = True
                    logger.info(
                        "Gap recovery %s [%s]: pozycja %s zamknięta jako %s (%+.2fR) na świecy %d",
                        sym,
                        sub.profile_id or "DEFAULT",
                        open_sig.id,
                        open_sig.outcome,
                        open_sig.pnl_r or 0.0,
                        candle.time,
                    )
                    break
                if open_sig.is_breakeven != was_be:
                    store.upsert_tracked_signal(open_sig)

            if not closed_during_gap:
                logger.info(
                    "Gap recovery %s [%s]: pozycja %s pozostaje OPEN po sprawdzeniu %d świec",
                    sym,
                    sub.profile_id or "DEFAULT",
                    open_sig.id,
                    len(gap_candles),
                )

        return resolved_entries, close_emails

    async def initialize(self) -> None:
        await self.configure(self._timeframe)

    async def configure(self, timeframe: TimeframeType) -> None:
        recovery_close_emails: list[
            tuple[SignalLogEntry, MarketProfile, TimeframeType]
        ] = []

        async with self._lock:
            self._timeframe = timeframe
            self._feed = self._build_feed(timeframe)
            self._pending_initial_sync.clear()

            for tracker in self._trackers.values():
                tracker.clear()
            self._evaluations.clear()

            store = self._active_store()
            if store is not None:
                open_signals, _ = self._load_persisted_signals_into_trackers(store)
                for sym, profile in self._profiles.items():
                    oldest_open = min(
                        (s.time for s in open_signals if s.symbol == sym),
                        default=None,
                    )
                    await self._sync_symbol_candles_with_store(
                        store, sym, profile, timeframe, oldest_open
                    )
                    _, emails = self._resolve_open_positions_on_gap(
                        store, sym, profile, timeframe
                    )
                    recovery_close_emails.extend(emails)

                pruned = store.prune_expired()
                if pruned > 0:
                    logger.info("Retencja SQLite: usunięto %d wygasłych świec", pruned)
                now_wall = time.time()
                self._last_prune_wall_time = now_wall
                self._last_poll_wall_time = now_wall
            else:
                histories, h1_histories = await self._fetch_initial_histories(timeframe)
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

        if self._email_notifier is not None:
            for closed_sig, profile, tf in recovery_close_emails:
                await self._email_notifier.notify_close(
                    closed_sig, profile, tf, is_gap_recovery=True
                )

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
        pending_recovery_close_emails: list[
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
            store = self._active_store()
            now_wall = time.time()
            wall_gap = (
                store is not None
                and self._last_poll_wall_time > 0.0
                and (now_wall - self._last_poll_wall_time) > max(120.0, tf_sec * 1.5)
            )
            any_symbol_ok = False

            for sym, result in zip(self._profiles, fetched):
                if isinstance(result, Exception) or not result:
                    continue
                any_symbol_ok = True

                profile = self._profiles[sym]
                subprofiles = profile.signal_profiles()
                dq = self._candles[sym]

                if sym in self._pending_initial_sync and len(dq) < self._warmup_bars:
                    if store is not None:
                        oldest_open = min(
                            (
                                open_sig.time
                                for sub in subprofiles
                                if (open_sig := self._trackers[self._tracker_key(sub)].get_open_signal(sym))
                                is not None
                            ),
                            default=None,
                        )
                        await self._sync_symbol_candles_with_store(
                            store, sym, profile, self._timeframe, oldest_open
                        )
                        resolved_gap, recovery_emails = self._resolve_open_positions_on_gap(
                            store, sym, profile, self._timeframe
                        )
                        changed_signals.extend(resolved_gap)
                        pending_recovery_close_emails.extend(recovery_emails)
                    else:
                        init_bars = await self._fetch_initial_with_backoff(
                            sym, count=self._warmup_bars, tf=self._timeframe
                        )
                        req_h1 = self._required_h1_warmup_bars(profile)
                        h1_bars: list[Candle] = []
                        if req_h1 > 0:
                            if self._timeframe == "H1" and len(init_bars) >= req_h1:
                                h1_bars = list(init_bars)
                            else:
                                try:
                                    h1_bars = await self._fetch_h1_initial(sym, count=req_h1)
                                except Exception:
                                    h1_bars = []
                        warmup_by_tracker = self._warmup_symbol(
                            sym, profile, init_bars, h1_bars
                        )
                        for tkey, entries in warmup_by_tracker.items():
                            self._trackers[tkey].extend_sorted(entries)
                        if init_bars:
                            self._pending_initial_sync.discard(sym)

                    if dq:
                        display_eval = self._evaluate_display(sym, profile)
                        if display_eval is not None:
                            self._evaluations[sym] = display_eval
                            updates.append((sym, dq[-1], display_eval))
                    continue

                await self._refresh_h1_if_needed(sym, profile, result)
                if store is not None and self._timeframe != "H1":
                    closed_h1 = [c for c in self._h1_candles[sym] if c.is_closed]
                    if closed_h1:
                        store.upsert_candles(sym, "H1", closed_h1[-5:])

                last_closed_ts = self._last_evaluated_closed_time[sym]
                earliest_in_result = min(c.time for c in result)
                candle_gap = (
                    store is not None
                    and last_closed_ts > 0
                    and earliest_in_result > (last_closed_ts + tf_sec)
                )
                startup_catchup = (
                    store is not None
                    and sym in self._pending_initial_sync
                    and last_closed_ts > 0
                )

                if store is not None and (candle_gap or wall_gap or startup_catchup):
                    gap_end_sec = max(c.time for c in result)
                    gap_bars = (
                        await self._fetch_candles_range_safe(
                            sym,
                            self._timeframe,
                            last_closed_ts + tf_sec,
                            gap_end_sec,
                        )
                        if last_closed_ts > 0
                        else []
                    )
                    by_time: dict[int, Candle] = {c.time: c for c in gap_bars}
                    for c in result:
                        by_time[c.time] = c
                    combined = [by_time[ts] for ts in sorted(by_time)]

                    closed_combined = [c for c in combined if c.is_closed]
                    if closed_combined:
                        store.upsert_candles(sym, self._timeframe, closed_combined)

                    for candle in combined:
                        if dq and candle.time < dq[-1].time:
                            continue
                        if dq and candle.time == dq[-1].time:
                            dq[-1] = candle
                        else:
                            dq.append(candle)

                    resolved_gap, recovery_emails = self._resolve_open_positions_on_gap(
                        store,
                        sym,
                        profile,
                        self._timeframe,
                        candles_by_time=closed_combined,
                    )
                    changed_signals.extend(resolved_gap)
                    pending_recovery_close_emails.extend(recovery_emails)

                    if closed_combined:
                        self._last_evaluated_closed_time[sym] = max(
                            self._last_evaluated_closed_time[sym],
                            max(c.time for c in closed_combined),
                        )
                    self._pending_initial_sync.discard(sym)
                    logger.info(
                        "Wykryto lukę czasową dla %s (%d świec zamkniętych) — zaktualizowano wskaźniki i pozycje OPEN bez otwierania historycznych wejść",
                        sym,
                        len(closed_combined),
                    )
                else:
                    self._pending_initial_sync.discard(sym)
                    for candle in result:
                        if dq and candle.time < dq[-1].time:
                            continue

                        if dq and candle.time == dq[-1].time:
                            dq[-1] = candle
                        else:
                            dq.append(candle)

                        if store is not None and candle.is_closed:
                            store.upsert_candles(sym, self._timeframe, [candle])

                        for sub in subprofiles:
                            if not sub.signals_enabled:
                                continue
                            sub_tracker = self._trackers[self._tracker_key(sub)]
                            open_before = sub_tracker.get_open_signal(sym)
                            was_be = open_before.is_breakeven if open_before is not None else False
                            resolved = sub_tracker.resolve_open_signals(
                                sym, candle, sub.digits
                            )
                            changed_signals.extend(resolved)
                            if store is not None:
                                for closed_sig in resolved:
                                    store.upsert_tracked_signal(closed_sig)
                                if (
                                    not resolved
                                    and open_before is not None
                                    and open_before.is_breakeven != was_be
                                ):
                                    store.upsert_tracked_signal(open_before)
                            if is_live_mode and self._email_notifier is not None:
                                for closed_sig in resolved:
                                    if closed_sig.outcome in ("WIN", "LOSS", "BE", "EOD_CLOSE"):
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
                                    if store is not None:
                                        store.upsert_tracked_signal(recorded)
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

            if any_symbol_ok:
                self._last_poll_wall_time = now_wall
            if (
                store is not None
                and (now_wall - self._last_prune_wall_time) >= PRUNE_INTERVAL_SEC
            ):
                pruned = store.prune_expired()
                self._last_prune_wall_time = now_wall
                if pruned > 0:
                    logger.info("Cykliczna retencja SQLite: usunięto %d wygasłych świec", pruned)

        if self._email_notifier is not None:
            if pending_open_emails:
                await self._email_notifier.notify_signal_batch(pending_open_emails)
            for closed_sig, profile, tf in pending_close_emails:
                await self._email_notifier.notify_close(
                    closed_sig, profile, tf, is_gap_recovery=False
                )
            for closed_sig, profile, tf in pending_recovery_close_emails:
                await self._email_notifier.notify_close(
                    closed_sig, profile, tf, is_gap_recovery=True
                )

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
            "timeframe": self._timeframe,
            "strategy_timeframe": self._timeframe,
            "signals_enabled": profile.signals_enabled,
            "profile_risk_rewards": self._configured_profile_risk_rewards(profile),
            "htf_bias": htf_bias,
            "candles": [c.to_chart_dict() for c in candles_list],
            "indicators": indicators,
            "evaluation": evaluation.to_dict() if evaluation else None,
        }

    async def get_chart_snapshot(
        self, symbol: str, timeframe: TimeframeType | None = None
    ) -> dict[str, Any]:
        if symbol not in self._profiles:
            raise KeyError(f"Nieznany symbol: {symbol}")
        target_tf: TimeframeType = timeframe or self._timeframe
        if target_tf not in TIMEFRAME_SECONDS:
            raise ValueError(f"Nieobsługiwany interwał wykresu: {target_tf}")

        if target_tf == self._timeframe:
            return self.get_snapshot(symbol)

        profile = self._profiles[symbol]
        tf_sec = TIMEFRAME_SECONDS[target_tf]
        now_sec = int(time.time())
        latest_closed_open_ts = ((now_sec // tf_sec) * tf_sec) - tf_sec
        target_limit = self._history_size

        candles_list: list[Candle] = []
        if self._store is not None:
            candles_list = self._store.load_candles(
                symbol, target_tf, limit=target_limit
            )
        elif target_tf == "H1" and self._h1_candles.get(symbol):
            candles_list = list(self._h1_candles[symbol])[-target_limit:]

        needs_initial = len(candles_list) < 250
        is_stale = (not candles_list) or (candles_list[-1].time < latest_closed_open_ts)

        if needs_initial:
            fetched: list[Candle] = []
            try:
                fetched = await self._fetch_tf_initial(symbol, target_tf, count=300)
            except Exception as exc:
                logger.warning(
                    "Błąd pobierania historii początkowej wykresu %s (%s): %s",
                    symbol,
                    target_tf,
                    exc,
                )
            closed_fetched = [c for c in fetched if c.is_closed]
            if closed_fetched:
                if self._store is not None:
                    self._store.upsert_candles(symbol, target_tf, closed_fetched)
                    candles_list = self._store.load_candles(
                        symbol, target_tf, limit=target_limit
                    )
                else:
                    candles_list = closed_fetched[-target_limit:]
        elif is_stale:
            delta_start = candles_list[-1].time + tf_sec
            delta_bars = await self._fetch_candles_range_safe(
                symbol, target_tf, delta_start, now_sec
            )
            closed_delta = [c for c in delta_bars if c.is_closed]
            if closed_delta:
                if self._store is not None:
                    self._store.upsert_candles(symbol, target_tf, closed_delta)
                    candles_list = self._store.load_candles(
                        symbol, target_tf, limit=target_limit
                    )
                else:
                    by_ts = {c.time: c for c in candles_list}
                    for c in closed_delta:
                        by_ts[c.time] = c
                    candles_list = [by_ts[ts] for ts in sorted(by_ts)[-target_limit:]]

        indicators = self._strategy.build_indicator_history(candles_list, profile.digits)
        evaluation = self._evaluations.get(symbol)
        htf_bias = (
            evaluation.htf_bias
            if evaluation is not None
            else self._current_htf_bias.get(symbol)
        )
        return {
            "symbol": symbol,
            "timeframe": target_tf,
            "strategy_timeframe": self._timeframe,
            "signals_enabled": profile.signals_enabled,
            "profile_risk_rewards": self._configured_profile_risk_rewards(profile),
            "htf_bias": htf_bias,
            "candles": [c.to_chart_dict() for c in candles_list],
            "indicators": indicators,
            "evaluation": evaluation.to_dict() if evaluation else None,
        }

    def get_overview(self) -> dict[str, dict[str, Any]]:
        return {sym: ev.to_dict() for sym, ev in self._evaluations.items()}

    def get_signal_log(self, limit: int = 50) -> list[dict[str, Any]]:
        all_entries: list[SignalLogEntry] = []
        for tracker in self._trackers.values():
            all_entries.extend(tracker.get_entries())
        ordered = sorted(
            all_entries,
            key=lambda item: (item.time, item.symbol, item.profile_id or ""),
            reverse=True,
        )
        return [item.to_dict() for item in ordered[:limit]]
