import os
import sqlite3
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal, cast

from .models import Candle, OutcomeType, SignalLogEntry, TimeframeType

DEFAULT_RETENTION_DAYS = int(os.getenv("GABTRADE_RETENTION_DAYS", "180"))


def resolve_db_path(custom_path: Path | str | None = None) -> Path:
    if custom_path is not None:
        return Path(custom_path).expanduser().resolve()
    env_path = os.getenv("GABTRADE_DB_PATH")
    if env_path:
        return Path(env_path).expanduser().resolve()
    backend_dir = Path(__file__).resolve().parent.parent
    return backend_dir / "data" / "market_data.db"


class CandleStore:
    """Lokalny magazyn świec OHLCV w SQLite z synchronizacją przyrostową i retencją."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        read_only: bool = False,
    ) -> None:
        self.db_path = resolve_db_path(db_path)
        self.retention_days = max(1, retention_days)
        self.read_only = read_only
        self._db_lock = threading.RLock()

        if read_only:
            if not self.db_path.exists():
                raise FileNotFoundError(f"Brak bazy SQLite: {self.db_path}")
            ro_uri = f"file:{self.db_path}?mode=ro"
            if not os.access(self.db_path.parent, os.W_OK):
                ro_uri = f"{ro_uri}&immutable=1"
            self._conn = sqlite3.connect(ro_uri, uri=True, timeout=30.0, check_same_thread=False)
            self._conn.execute("PRAGMA temp_store = MEMORY;")
            return

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        self._configure_db()
        self._create_schema()

    def _configure_db(self) -> None:
        self._conn.execute("PRAGMA auto_vacuum = INCREMENTAL;")
        self._conn.execute("PRAGMA journal_mode = WAL;")
        self._conn.execute("PRAGMA synchronous = NORMAL;")
        self._conn.execute("PRAGMA temp_store = MEMORY;")

    def _create_schema(self) -> None:
        with self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS candles (
                    symbol TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    time INTEGER NOT NULL,
                    open REAL NOT NULL,
                    high REAL NOT NULL,
                    low REAL NOT NULL,
                    close REAL NOT NULL,
                    volume REAL NOT NULL,
                    spread REAL NOT NULL,
                    PRIMARY KEY (symbol, timeframe, time)
                ) WITHOUT ROWID;
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sync_meta (
                    symbol TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    earliest_checked INTEGER NOT NULL,
                    last_sync INTEGER NOT NULL,
                    PRIMARY KEY (symbol, timeframe)
                ) WITHOUT ROWID;
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tracked_signals (
                    id TEXT PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    profile_id TEXT,
                    profile_label TEXT,
                    strategy TEXT NOT NULL DEFAULT 'PullbackStrategy',
                    direction TEXT NOT NULL,
                    status TEXT NOT NULL,
                    entry_price REAL NOT NULL,
                    sl REAL NOT NULL,
                    tp REAL NOT NULL,
                    sl_pct REAL NOT NULL DEFAULT 0.0,
                    tp_pct REAL NOT NULL DEFAULT 0.0,
                    rr REAL NOT NULL,
                    eod_close_utc TEXT,
                    opened_at INTEGER NOT NULL,
                    closed_at INTEGER,
                    exit_price REAL,
                    pnl_r REAL,
                    pnl_pts REAL,
                    reason TEXT NOT NULL DEFAULT '',
                    confidence REAL NOT NULL DEFAULT 0.0,
                    is_breakeven INTEGER NOT NULL DEFAULT 0,
                    is_time_exit INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_tracked_signals_status_opened
                    ON tracked_signals (status, opened_at DESC);
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS email_alert_log (
                    dedup_key TEXT PRIMARY KEY,
                    sent_date_utc TEXT NOT NULL,
                    sent_at INTEGER NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'signal',
                    symbol TEXT NOT NULL DEFAULT '',
                    profile_id TEXT
                ) WITHOUT ROWID;
                """
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_email_alert_log_date
                    ON email_alert_log (sent_date_utc);
                """
            )

    def close(self) -> None:
        with self._db_lock:
            self._conn.close()

    def __enter__(self) -> "CandleStore":
        return self

    def __exit__(self, _exc_type, _exc_val, _exc_tb) -> None:
        self.close()

    def upsert_candles(
        self,
        symbol: str,
        timeframe: TimeframeType,
        candles: Sequence[Candle],
    ) -> int:
        rows = [
            (
                symbol,
                timeframe,
                c.time,
                c.open,
                c.high,
                c.low,
                c.close,
                c.volume,
                c.spread,
            )
            for c in candles
            if c.is_closed
        ]
        if not rows:
            return 0

        with self._db_lock, self._conn:
            self._conn.executemany(
                """
                INSERT OR REPLACE INTO candles (
                    symbol, timeframe, time, open, high, low, close, volume, spread
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                rows,
            )
        return len(rows)

    def get_bounds(
        self, symbol: str, timeframe: TimeframeType
    ) -> tuple[int | None, int | None, int]:
        with self._db_lock:
            row = self._conn.execute(
                """
                SELECT MIN(time), MAX(time), COUNT(*)
                FROM candles
                WHERE symbol = ? AND timeframe = ?;
                """,
                (symbol, timeframe),
            ).fetchone()
        if not row or row[2] == 0:
            return None, None, 0
        return int(row[0]), int(row[1]), int(row[2])

    def get_earliest_checked(
        self, symbol: str, timeframe: TimeframeType
    ) -> int | None:
        with self._db_lock:
            row = self._conn.execute(
                """
                SELECT earliest_checked
                FROM sync_meta
                WHERE symbol = ? AND timeframe = ?;
                """,
                (symbol, timeframe),
            ).fetchone()
        return int(row[0]) if row else None

    def mark_sync(
        self,
        symbol: str,
        timeframe: TimeframeType,
        earliest_checked: int,
        synced_at: int | None = None,
    ) -> None:
        ts = synced_at if synced_at is not None else int(time.time())
        with self._db_lock:
            prev = self.get_earliest_checked(symbol, timeframe)
            effective_earliest = (
                min(prev, earliest_checked) if prev is not None else earliest_checked
            )
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO sync_meta (symbol, timeframe, earliest_checked, last_sync)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(symbol, timeframe) DO UPDATE SET
                        earliest_checked = excluded.earliest_checked,
                        last_sync = excluded.last_sync;
                    """,
                    (symbol, timeframe, effective_earliest, ts),
                )

    def load_candles(
        self,
        symbol: str,
        timeframe: TimeframeType,
        start_time: int | None = None,
        end_time: int | None = None,
        limit: int | None = None,
    ) -> list[Candle]:
        clauses = ["symbol = ?", "timeframe = ?"]
        params: list[Any] = [symbol, timeframe]

        if start_time is not None:
            clauses.append("time >= ?")
            params.append(start_time)
        if end_time is not None:
            clauses.append("time <= ?")
            params.append(end_time)

        where_sql = " AND ".join(clauses)

        with self._db_lock:
            if limit is not None:
                query = (
                    f"SELECT time, open, high, low, close, volume, spread "
                    f"FROM candles WHERE {where_sql} ORDER BY time DESC LIMIT ?;"
                )
                params.append(limit)
                rows = self._conn.execute(query, params).fetchall()
                rows.reverse()
            else:
                query = (
                    f"SELECT time, open, high, low, close, volume, spread "
                    f"FROM candles WHERE {where_sql} ORDER BY time ASC;"
                )
                rows = self._conn.execute(query, params).fetchall()

        return [
            Candle(
                time=int(r[0]),
                open=float(r[1]),
                high=float(r[2]),
                low=float(r[3]),
                close=float(r[4]),
                volume=float(r[5]),
                spread=float(r[6]),
                is_closed=True,
            )
            for r in rows
        ]

    def prune_expired(
        self,
        retention_days: int | None = None,
        now_sec: int | None = None,
    ) -> int:
        days = max(1, retention_days if retention_days is not None else self.retention_days)
        now = now_sec if now_sec is not None else int(time.time())
        cutoff_ts = now - (days * 86_400)

        with self._db_lock:
            with self._conn:
                cursor = self._conn.execute(
                    "DELETE FROM candles WHERE time < ?;",
                    (cutoff_ts,),
                )
                deleted = cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
                if deleted > 0:
                    self._conn.execute(
                        """
                        UPDATE sync_meta
                        SET earliest_checked = ?
                        WHERE earliest_checked < ?;
                        """,
                        (cutoff_ts, cutoff_ts),
                    )

            if deleted > 0:
                self._conn.execute("PRAGMA incremental_vacuum;")

        return deleted

    @staticmethod
    def _signal_entry_to_row(entry: SignalLogEntry) -> tuple[Any, ...]:
        closed_at = entry.closed_at if entry.closed_at is not None else entry.resolved_time
        return (
            entry.id,
            entry.symbol,
            entry.profile_id,
            entry.profile_label,
            entry.strategy,
            entry.signal,
            entry.outcome,
            float(entry.entry),
            float(entry.stop_loss),
            float(entry.take_profit),
            float(entry.sl_pct),
            float(entry.tp_pct),
            float(entry.risk_reward),
            entry.eod_close_utc,
            int(entry.time),
            int(closed_at) if closed_at is not None else None,
            float(entry.exit_price) if entry.exit_price is not None else None,
            float(entry.pnl_r) if entry.pnl_r is not None else None,
            float(entry.pnl_points) if entry.pnl_points is not None else None,
            entry.reason,
            float(entry.confidence),
            1 if entry.is_breakeven else 0,
            1 if entry.is_time_exit else 0,
        )

    @staticmethod
    def _row_to_signal_entry(row: tuple[Any, ...]) -> SignalLogEntry:
        closed_at = int(row[15]) if row[15] is not None else None
        return SignalLogEntry(
            id=str(row[0]),
            symbol=str(row[1]),
            profile_id=str(row[2]) if row[2] is not None else None,
            profile_label=str(row[3]) if row[3] is not None else None,
            strategy=str(row[4]),
            signal=cast(Literal["BUY", "SELL"], str(row[5])),
            outcome=cast(OutcomeType, str(row[6])),
            entry=float(row[7]),
            stop_loss=float(row[8]),
            take_profit=float(row[9]),
            sl_pct=float(row[10]),
            tp_pct=float(row[11]),
            risk_reward=float(row[12]),
            eod_close_utc=str(row[13]) if row[13] is not None else None,
            time=int(row[14]),
            closed_at=closed_at,
            resolved_time=closed_at,
            exit_price=float(row[16]) if row[16] is not None else None,
            pnl_r=float(row[17]) if row[17] is not None else None,
            pnl_points=float(row[18]) if row[18] is not None else None,
            reason=str(row[19]),
            confidence=float(row[20]),
            is_breakeven=bool(row[21]),
            is_time_exit=bool(row[22]),
        )

    def upsert_tracked_signal(self, entry: SignalLogEntry) -> None:
        self.upsert_tracked_signals([entry])

    def upsert_tracked_signals(self, entries: Sequence[SignalLogEntry]) -> None:
        if not entries:
            return
        if self.read_only:
            raise RuntimeError("CandleStore jest otwarty w trybie read-only")
        rows = [self._signal_entry_to_row(e) for e in entries]
        with self._db_lock, self._conn:
            self._conn.executemany(
                """
                INSERT OR REPLACE INTO tracked_signals (
                    id, symbol, profile_id, profile_label, strategy, direction, status,
                    entry_price, sl, tp, sl_pct, tp_pct, rr, eod_close_utc,
                    opened_at, closed_at, exit_price, pnl_r, pnl_pts,
                    reason, confidence, is_breakeven, is_time_exit
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                rows,
            )

    def load_open_tracked_signals(self) -> list[SignalLogEntry]:
        with self._db_lock:
            rows = self._conn.execute(
                """
                SELECT
                    id, symbol, profile_id, profile_label, strategy, direction, status,
                    entry_price, sl, tp, sl_pct, tp_pct, rr, eod_close_utc,
                    opened_at, closed_at, exit_price, pnl_r, pnl_pts,
                    reason, confidence, is_breakeven, is_time_exit
                FROM tracked_signals
                WHERE status = 'OPEN'
                ORDER BY opened_at ASC;
                """
            ).fetchall()
        return [self._row_to_signal_entry(r) for r in rows]

    def load_recent_closed_tracked_signals(self, limit: int = 50) -> list[SignalLogEntry]:
        safe_limit = max(1, limit)
        with self._db_lock:
            rows = self._conn.execute(
                """
                SELECT
                    id, symbol, profile_id, profile_label, strategy, direction, status,
                    entry_price, sl, tp, sl_pct, tp_pct, rr, eod_close_utc,
                    opened_at, closed_at, exit_price, pnl_r, pnl_pts,
                    reason, confidence, is_breakeven, is_time_exit
                FROM tracked_signals
                WHERE status != 'OPEN'
                ORDER BY COALESCE(closed_at, opened_at) DESC, opened_at DESC
                LIMIT ?;
                """,
                (safe_limit,),
            ).fetchall()
        return [self._row_to_signal_entry(r) for r in rows]

    def has_email_alert(self, dedup_key: str) -> bool:
        with self._db_lock:
            row = self._conn.execute(
                "SELECT 1 FROM email_alert_log WHERE dedup_key = ? LIMIT 1;",
                (dedup_key,),
            ).fetchone()
        return row is not None

    def count_email_alerts_for_date(self, sent_date_utc: str) -> int:
        with self._db_lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM email_alert_log WHERE sent_date_utc = ?;",
                (sent_date_utc,),
            ).fetchone()
        return int(row[0]) if row else 0

    def record_email_alert(
        self,
        dedup_key: str,
        sent_date_utc: str,
        *,
        sent_at: int | None = None,
        kind: str = "signal",
        symbol: str = "",
        profile_id: str | None = None,
    ) -> None:
        if self.read_only:
            raise RuntimeError("CandleStore jest otwarty w trybie read-only")
        ts = sent_at if sent_at is not None else int(time.time())
        with self._db_lock, self._conn:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO email_alert_log (
                    dedup_key, sent_date_utc, sent_at, kind, symbol, profile_id
                ) VALUES (?, ?, ?, ?, ?, ?);
                """,
                (dedup_key, sent_date_utc, ts, kind, symbol, profile_id),
            )

    def file_size_mb(self) -> float:
        if not self.db_path.exists():
            return 0.0
        total_bytes = self.db_path.stat().st_size
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{self.db_path}{suffix}")
            if sidecar.exists():
                total_bytes += sidecar.stat().st_size
        return total_bytes / (1024 * 1024)