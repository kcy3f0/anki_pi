# adapters/sqlite_adapter.py
from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
import threading
import weakref
from typing import Any, Callable

from adapters.schema import SCHEMA_SQL

logger = logging.getLogger(__name__)

_LEGACY_INDEX_DROPS = (
    "DROP INDEX IF EXISTS idx_card_decks_card_id",
    "DROP INDEX IF EXISTS idx_exam_decks_exam_id",
    "DROP INDEX IF EXISTS idx_exam_folders_exam_id",
    "DROP INDEX IF EXISTS idx_cards_state_reps",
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

    def _init_schema(self) -> None:
        conn = self._get_conn()
        conn.executescript(SCHEMA_SQL)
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
        conn.commit()

    def execute(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        conn = self._get_conn()
        sql_head = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else ""
        if sql_head in ("INSERT", "UPDATE", "DELETE", "REPLACE"):
            if conn.in_transaction:
                conn.rollback()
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
            conn.rollback()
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
            conn.rollback()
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
