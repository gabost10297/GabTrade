import os
import sqlite3
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .models import Candle, TimeframeType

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

        if read_only:
            if not self.db_path.exists():
                raise FileNotFoundError(f"Brak bazy SQLite: {self.db_path}")
            ro_uri = f"file:{self.db_path}?mode=ro"
            if not os.access(self.db_path.parent, os.W_OK):
                ro_uri = f"{ro_uri}&immutable=1"
            self._conn = sqlite3.connect(ro_uri, uri=True, timeout=30.0)
            self._conn.execute("PRAGMA temp_store = MEMORY;")
            return

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0)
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

    def close(self) -> None:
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

        with self._conn:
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

    def file_size_mb(self) -> float:
        if not self.db_path.exists():
            return 0.0
        total_bytes = self.db_path.stat().st_size
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{self.db_path}{suffix}")
            if sidecar.exists():
                total_bytes += sidecar.stat().st_size
        return total_bytes / (1024 * 1024)