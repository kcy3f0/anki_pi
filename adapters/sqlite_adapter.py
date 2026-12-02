# adapters/sqlite_adapter.py
from __future__ import annotations

from datetime import datetime, timezone
import contextlib
import logging
import os
from pathlib import Path
import sqlite3
import threading
import weakref
from typing import Any, Callable

from adapters.schema import SCHEMA_STATEMENTS
from domain.time_provider import SystemTimeProvider

logger = logging.getLogger(__name__)

CURRENT_SCHEMA_VERSION = 1
_MAX_PRE_MIGRATE_BACKUPS = 5

_LEGACY_INDEX_DROPS = (
    "DROP INDEX IF EXISTS idx_card_decks_card_id",
    "DROP INDEX IF EXISTS idx_exam_decks_exam_id",
    "DROP INDEX IF EXISTS idx_exam_folders_exam_id",
    "DROP INDEX IF EXISTS idx_cards_state_reps",
    "DROP INDEX IF EXISTS idx_exams_date",
    "DROP INDEX IF EXISTS idx_exams_processed",
    "DROP INDEX IF EXISTS idx_card_decks_deck_card",
    "DROP INDEX IF EXISTS idx_exams_date_processed",
)
_UNIQUE_NAME_TARGETS = (
    (
        "folders",
        "idx_folders_name_unique",
        "SELECT 1 FROM folders GROUP BY name HAVING COUNT(*) > 1 LIMIT 1",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_folders_name_unique ON folders(name)",
    ),
    (
        "decks",
        "idx_decks_name_unique",
        "SELECT 1 FROM decks GROUP BY name HAVING COUNT(*) > 1 LIMIT 1",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_decks_name_unique ON decks(name)",
    ),
)


class SqliteAdapter:
    """生產環境 SQLite 適配器：thread-local 連線重用與 BEGIN IMMEDIATE 寫入保護。"""

    _instances_lock = threading.Lock()
    _instances: weakref.WeakSet[SqliteAdapter] = weakref.WeakSet()

    def __init__(self, path: str = "flashcards.db", auto_init: bool = True):
        self._path = path
        self._local = threading.local()
        self._lock = threading.Lock()
        self._conns: list[sqlite3.Connection] = []
        self._generation = 0
        with SqliteAdapter._instances_lock:
            SqliteAdapter._instances.add(self)
        if auto_init:
            self._init_schema()

    @property
    def path(self) -> str:
        return self._path

    @path.setter
    def path(self, value: str) -> None:
        if value != self._path:
            self.close()
            self._path = value

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            conn.execute("PRAGMA journal_mode = WAL;")
        except sqlite3.OperationalError:
            pass
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.execute("PRAGMA busy_timeout = 30000;")
        return conn

    def _get_conn(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        local_path = getattr(self._local, "path", None)
        local_gen = getattr(self._local, "generation", None)
        if (
            conn is not None
            and local_path == self._path
            and local_gen == self._generation
        ):
            return conn

        if conn is not None:
            self._discard_local_conn(conn)

        conn = self._open_connection()
        with self._lock:
            gen = self._generation
            self._conns.append(conn)
        self._local.conn = conn
        self._local.path = self._path
        self._local.generation = gen
        return conn

    def _discard_local_conn(self, conn: sqlite3.Connection) -> None:
        with self._lock:
            if conn in self._conns:
                self._conns.remove(conn)
        try:
            conn.close()
        except sqlite3.Error:
            pass
        self._local.conn = None
        self._local.path = None
        self._local.generation = None

    def _is_memory_db(self) -> bool:
        return self._path == ":memory:" or self._path.startswith("file::memory:")

    def _backup_before_migration(self, current_version: int) -> None:
        if self._is_memory_db() or not os.path.isfile(self._path):
            return
        from scripts.sqlite_backup import backup_database

        db_path = Path(self._path).resolve()
        backups_dir = db_path.parent / "backups"
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        backup_path = (
            backups_dir
            / f"flashcards_pre_migrate_v{current_version}_to_v{CURRENT_SCHEMA_VERSION}_{ts}_{os.getpid()}.db"
        )
        backup_database(db_path, backup_path)
        existing_backups = sorted(
            backups_dir.glob("flashcards_pre_migrate_*.db"),
            key=lambda p: (p.stat().st_mtime, p.name),
            reverse=True,
        )
        for old_backup in existing_backups[_MAX_PRE_MIGRATE_BACKUPS:]:
            with contextlib.suppress(OSError):
                old_backup.unlink()

    def _migrate_v0_to_v1(self, conn: sqlite3.Connection) -> None:
        for stmt in SCHEMA_STATEMENTS:
            conn.execute(stmt)
        for drop_sql in _LEGACY_INDEX_DROPS:
            conn.execute(drop_sql)
        for table, idx_name, dup_sql, create_idx_sql in _UNIQUE_NAME_TARGETS:
            dup = conn.execute(dup_sql).fetchone()
            if dup:
                logger.warning(
                    "資料表 %s 已存在重複名稱，略過建立唯一索引 %s（不影響啟動）。",
                    table,
                    idx_name,
                )
            else:
                conn.execute(create_idx_sql)

        time_provider = SystemTimeProvider()
        rows = conn.execute(
            "SELECT id, next_review FROM cards "
            "WHERE next_review IS NOT NULL AND next_review != '' "
            "AND next_review NOT LIKE '%+00:00'"
        ).fetchall()
        updates: list[tuple[str, int]] = []
        for r in rows:
            normalized = time_provider.format_iso(r["next_review"])
            if normalized and normalized != r["next_review"]:
                updates.append((normalized, int(r["id"])))
        if updates:
            conn.executemany("UPDATE cards SET next_review = ? WHERE id = ?", updates)
        conn.execute(
            "UPDATE cards SET state = 0 WHERE state = 1 AND (reps IS NULL OR reps = 0)"
        )

    def _init_schema(self) -> None:
        conn = self._get_conn()
        row = conn.execute("PRAGMA user_version").fetchone()
        current_version = int(row[0]) if row else 0
        if current_version >= CURRENT_SCHEMA_VERSION:
            return

        has_tables = (
            conn.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%' LIMIT 1"
            ).fetchone()
            is not None
        )
        if conn.in_transaction:
            conn.commit()
        if has_tables:
            self._backup_before_migration(current_version)

        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("PRAGMA user_version").fetchone()
            current_version = int(row[0]) if row else 0
            if current_version >= CURRENT_SCHEMA_VERSION:
                if conn.in_transaction:
                    conn.commit()
                return
            if current_version < 1:
                self._migrate_v0_to_v1(conn)
            conn.execute(f"PRAGMA user_version = {CURRENT_SCHEMA_VERSION}")
            if conn.in_transaction:
                conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise

    def execute(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        conn = self._get_conn()
        sql_head = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else ""
        if sql_head in ("INSERT", "UPDATE", "DELETE", "REPLACE"):
            if conn.in_transaction:
                raise RuntimeError("Nested transaction is not supported")
            conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = conn.execute(sql, params)
                rows = (
                    [dict(r) for r in cursor.fetchall()] if cursor.description else []
                )
                if conn.in_transaction:
                    conn.commit()
                return rows
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise
        if sql_head in ("CREATE", "DROP", "ALTER"):
            with conn:
                cursor = conn.execute(sql, params)
                return (
                    [dict(r) for r in cursor.fetchall()] if cursor.description else []
                )
        cursor = conn.execute(sql, params)
        return [dict(r) for r in cursor.fetchall()] if cursor.description else []

    def execute_many(self, sql: str, params_list: list[tuple]) -> None:
        if not params_list:
            return
        conn = self._get_conn()
        if conn.in_transaction:
            raise RuntimeError("Nested transaction is not supported")
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.executemany(sql, params_list)
            if conn.in_transaction:
                conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise

    def transaction(
        self, fn: Callable[[sqlite3.Connection], Any], *, immediate: bool = True
    ) -> Any:
        """在同一連線執行多條 SQL，自動 commit/rollback；寫入交易預設使用 BEGIN IMMEDIATE。"""
        conn = self._get_conn()
        if conn.in_transaction:
            raise RuntimeError("Nested transaction is not supported")
        conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        try:
            result = fn(conn)
            if conn.in_transaction:
                conn.commit()
            return result
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise

    def close(self) -> None:
        with self._lock:
            self._generation += 1
            conns = list(self._conns)
            self._conns.clear()
        for conn in conns:
            try:
                if conn.in_transaction:
                    conn.rollback()
            except sqlite3.Error:
                pass
            try:
                conn.close()
            except sqlite3.Error:
                pass
        self._local.conn = None
        self._local.path = None
        self._local.generation = None

    @classmethod
    def clear_connections(cls, path: str | None = None) -> None:
        with cls._instances_lock:
            adapters = list(cls._instances)
        target = os.path.abspath(path) if path is not None else None
        for adapter in adapters:
            if target is None or os.path.abspath(adapter.path) == target:
                adapter.close()

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.close()
