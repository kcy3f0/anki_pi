# repos/folder_deck_repo.py
from __future__ import annotations

import sqlite3

from domain.models import DeckRow, FolderWithDecks
from domain.protocols import DatabaseAdapter, TimeProvider
from schedulers.distribution import sync_cards_for_active_exams


class FolderDeckRepoImpl:
    def __init__(self, adapter: DatabaseAdapter, time_provider: TimeProvider):
        self.adapter = adapter
        self.time = time_provider

    def list_folders_with_decks(self) -> tuple[list[FolderWithDecks], list[DeckRow]]:
        now = self.time.now_utc()
        now_str = self.time.format_iso(now)
        day_cutoff_str = self.time.format_iso(self.time.day_cutoff_utc(now))

        def _tx(conn):
            folders = conn.execute("SELECT * FROM folders").fetchall()
            stats_rows = conn.execute(
                """
                SELECT cd.deck_id,
                       SUM(CASE
                           WHEN (c.reps = 0 OR c.reps IS NULL)
                             AND c.next_review <= ?
                           THEN 1 ELSE 0
                       END) as new_count,
                       SUM(CASE
                           WHEN c.reps > 0 AND (
                               (c.state IN (1, 3) AND c.next_review <= ?)
                               OR ((c.state NOT IN (1, 3) OR c.state IS NULL)
                                   AND c.next_review <= ?)
                           ) THEN 1
                           ELSE 0
                       END) as due_count
                FROM card_decks cd
                JOIN cards c ON cd.card_id = c.id
                GROUP BY cd.deck_id
                """,
                (now_str, now_str, day_cutoff_str),
            ).fetchall()
            deck_folders_rows = conn.execute(
                """
                SELECT df.folder_id, d.* FROM decks d
                JOIN deck_folders df ON d.id = df.deck_id
                """
            ).fetchall()
            unassigned_decks = conn.execute(
                """
                SELECT d.* FROM decks d
                LEFT JOIN deck_folders df ON d.id = df.deck_id
                WHERE df.folder_id IS NULL
                """
            ).fetchall()
            return folders, stats_rows, deck_folders_rows, unassigned_decks

        folders, stats_rows, deck_folders_rows, unassigned_decks = (
            self.adapter.transaction(_tx, immediate=False)
        )

        deck_stats = {
            row["deck_id"]: {
                "new_count": row["new_count"],
                "due_count": row["due_count"],
            }
            for row in stats_rows
        }

        folder_decks_map: dict[int, list[DeckRow]] = {}
        for row in deck_folders_rows:
            fid = row["folder_id"]
            d_dict = dict(row)
            del d_dict["folder_id"]
            stats = deck_stats.get(d_dict["id"], {"new_count": 0, "due_count": 0})
            d_dict.update(stats)
            folder_decks_map.setdefault(fid, []).append(DeckRow(**d_dict))

        folder_list = []
        for f in folders:
            f_dict = dict(f)
            f_dict["decks"] = folder_decks_map.get(f["id"], [])
            folder_list.append(FolderWithDecks(**f_dict))

        unassigned_list = []
        for d in unassigned_decks:
            d_dict = dict(d)
            stats = deck_stats.get(d["id"], {"new_count": 0, "due_count": 0})
            d_dict.update(stats)
            unassigned_list.append(DeckRow(**d_dict))

        return folder_list, unassigned_list

    def create_folder(self, name: str) -> int:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("資料夾名稱不能為空！")

        def _tx(conn):
            cur = conn.cursor()
            dup = cur.execute(
                "SELECT id FROM folders WHERE LOWER(TRIM(name)) = LOWER(?)",
                (clean_name,),
            ).fetchone()
            if dup:
                raise ValueError(f"資料夾「{clean_name}」已存在！")
            try:
                cur.execute("INSERT INTO folders (name) VALUES (?)", (clean_name,))
                return cur.lastrowid
            except sqlite3.IntegrityError:
                raise ValueError(f"資料夾「{clean_name}」已存在！")

        return self.adapter.transaction(_tx)

    def delete_folder(self, folder_id: int) -> None:
        def _tx(conn):
            conn.execute("DELETE FROM deck_folders WHERE folder_id = ?", (folder_id,))
            conn.execute("DELETE FROM folders WHERE id = ?", (folder_id,))

        self.adapter.transaction(_tx)

    def create_deck(self, name: str, folder_ids: list[int] | None = None) -> int:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("牌組名稱不能為空！")

        def _tx(conn):
            cur = conn.cursor()
            dup = cur.execute(
                "SELECT id FROM decks WHERE LOWER(TRIM(name)) = LOWER(?)",
                (clean_name,),
            ).fetchone()
            if dup:
                raise ValueError(f"牌組「{clean_name}」已存在！")
            try:
                cur.execute("INSERT INTO decks (name) VALUES (?)", (clean_name,))
                deck_id = cur.lastrowid
            except sqlite3.IntegrityError:
                raise ValueError(f"牌組「{clean_name}」已存在！")
            if folder_ids:
                try:
                    cur.executemany(
                        "INSERT OR IGNORE INTO deck_folders (deck_id, folder_id) VALUES (?, ?)",
                        [(deck_id, fid) for fid in folder_ids],
                    )
                except sqlite3.IntegrityError:
                    raise ValueError("所選資料夾不存在或已被刪除！")
            return deck_id

        return self.adapter.transaction(_tx)

    def update_deck(
        self,
        deck_id: int,
        name: str,
        folder_ids: list[int] | None = None,
        card_type: str | None = None,
    ) -> None:
        if card_type not in (None, "recognize", "spell"):
            raise ValueError("無效的卡片類型！")
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("牌組名稱不能為空！")

        def _tx(conn):
            cur = conn.cursor()
            dup = cur.execute(
                "SELECT id FROM decks WHERE LOWER(TRIM(name)) = LOWER(?) AND id != ?",
                (clean_name, deck_id),
            ).fetchone()
            if dup:
                raise ValueError(f"牌組名稱「{clean_name}」已被其他牌組使用！")
            try:
                cur.execute(
                    "UPDATE decks SET name = ? WHERE id = ?", (clean_name, deck_id)
                )
            except sqlite3.IntegrityError:
                raise ValueError(f"牌組名稱「{clean_name}」已被其他牌組使用！")
            if cur.rowcount == 0:
                raise ValueError("找不到該牌組！")
            old_folder_ids = {
                r["folder_id"]
                for r in cur.execute(
                    "SELECT folder_id FROM deck_folders WHERE deck_id = ?", (deck_id,)
                ).fetchall()
            }
            cur.execute("DELETE FROM deck_folders WHERE deck_id = ?", (deck_id,))
            if folder_ids:
                try:
                    cur.executemany(
                        "INSERT OR IGNORE INTO deck_folders (deck_id, folder_id) VALUES (?, ?)",
                        [(deck_id, fid) for fid in folder_ids],
                    )
                except sqlite3.IntegrityError:
                    raise ValueError("所選資料夾不存在或已被刪除！")
            if card_type is not None:
                cur.execute(
                    "UPDATE cards SET card_type = ? WHERE id IN "
                    "(SELECT card_id FROM card_decks WHERE deck_id = ?)",
                    (card_type, deck_id),
                )
            added_folder_ids = set(folder_ids or []) - old_folder_ids
            if added_folder_ids:
                card_rows = cur.execute(
                    "SELECT card_id FROM card_decks WHERE deck_id = ?", (deck_id,)
                ).fetchall()
                if card_rows:
                    sync_cards_for_active_exams(
                        conn,
                        [r["card_id"] for r in card_rows],
                        self.time.now_utc(),
                        self.time,
                    )

        self.adapter.transaction(_tx)

    def delete_deck(self, deck_id: int) -> None:
        def _tx(conn):
            conn.execute("DELETE FROM deck_folders WHERE deck_id = ?", (deck_id,))
            conn.execute("DELETE FROM card_decks WHERE deck_id = ?", (deck_id,))
            conn.execute("DELETE FROM decks WHERE id = ?", (deck_id,))
            # Deleting a container preserves its cards and review history.
            # Cards without decks remain available in the card library.

        self.adapter.transaction(_tx)

    def get_deck_by_id(self, deck_id: int) -> DeckRow | None:
        rows = self.adapter.execute(
            "SELECT id, name FROM decks WHERE id = ?", (deck_id,)
        )
        if not rows:
            return None
        return DeckRow(**rows[0])

    def get_folder_name(self, folder_id: int) -> str | None:
        rows = self.adapter.execute(
            "SELECT name FROM folders WHERE id = ?", (folder_id,)
        )
        return rows[0]["name"] if rows else None

    def get_deck_folders(self, deck_id: int) -> list[int]:
        rows = self.adapter.execute(
            "SELECT folder_id FROM deck_folders WHERE deck_id = ?", (deck_id,)
        )
        return [r["folder_id"] for r in rows]

    def list_all_decks(self) -> list[DeckRow]:
        rows = self.adapter.execute("SELECT * FROM decks")
        return [DeckRow(**dict(r)) for r in rows]

    def list_all_folders(self) -> list[FolderWithDecks]:
        rows = self.adapter.execute("SELECT id, name FROM folders")
        return [FolderWithDecks(id=r["id"], name=r["name"], decks=[]) for r in rows]
