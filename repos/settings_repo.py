# repos/settings_repo.py
from __future__ import annotations

from typing import Any

from domain.protocols import DatabaseAdapter


class SettingsRepoImpl:
    def __init__(self, adapter: DatabaseAdapter):
        self.adapter = adapter

    def get(self, key: str, default: str | None = None) -> str | None:
        rows = self.adapter.execute("SELECT value FROM settings WHERE key = ?", (key,))
        if rows:
            return rows[0]["value"]
        return default

    def get_many(self, keys: tuple[str, ...], conn: Any = None) -> dict[str, str]:
        if not keys:
            return {}
        placeholders = ",".join("?" for _ in keys)
        # Placeholders contains only "?" tokens.
        sql = f"SELECT key, value FROM settings WHERE key IN ({placeholders})"  # nosec B608
        if conn is not None:
            rows = conn.execute(sql, keys).fetchall()
            return {r["key"]: r["value"] for r in rows if r["value"] is not None}
        rows = self.adapter.execute(sql, keys)
        return {r["key"]: r["value"] for r in rows if r["value"] is not None}

    def set(self, key: str, value: str) -> None:
        def _tx(conn):
            cur = conn.cursor()
            row = cur.execute("SELECT 1 FROM settings WHERE key = ?", (key,)).fetchone()
            if row:
                cur.execute("UPDATE settings SET value = ? WHERE key = ?", (value, key))
            else:
                cur.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?)", (key, value)
                )

        self.adapter.transaction(_tx)

    def clear_all_data(self) -> None:
        def _clear(conn):
            # Related rows (including logs) are removed by foreign-key cascades.
            conn.execute("DELETE FROM cards")
            conn.execute("DELETE FROM decks")
            conn.execute("DELETE FROM folders")
            conn.execute("DELETE FROM exams")
            conn.execute("DELETE FROM sqlite_sequence")
            conn.execute("DELETE FROM settings WHERE key = 'learning_reset_revlog_id'")

        self.adapter.transaction(_clear)
