# repos/card_repo.py
from __future__ import annotations
import csv
import io
import logging
import sqlite3
from datetime import datetime, timedelta
from typing import List, Tuple, Any
from adapters.sql_helpers import (
    EXAM_DECKS_SUBQUERY,
    chunked,
    escape_like,
    fetch_card_decks,
)
from domain.protocols import DatabaseAdapter, CardScope, TimeProvider
from domain.models import CardRow, CardState, ScheduledReview, DailyNewLimitReached

logger = logging.getLogger(__name__)


class CardRepoImpl:
    # CSV 匯入限制
    CSV_MAX_SIZE = 1024 * 1024  # 1MB
    CSV_MAX_ROWS = 10000  # 最大匯入筆數
    FIELD_MAX_LENGTH = 500  # 每個欄位最大長度

    def __init__(self, adapter: DatabaseAdapter, time_provider: TimeProvider):
        self.adapter = adapter
        self.time = time_provider

    def _validate_front(self, front: str) -> str:
        front = front.strip()
        if len(front) > self.FIELD_MAX_LENGTH:
            raise ValueError(f"正面最多 {self.FIELD_MAX_LENGTH} 個字元，請縮短後再試。")
        return front

    @staticmethod
    def _merged_card_type(existing_type: str | None, incoming_type: str) -> str:
        if existing_type == "spell" or incoming_type == "spell":
            return "spell"
        return existing_type or "recognize"

    def get_by_id(self, card_id: int) -> CardRow | None:
        def _tx(conn):
            row = conn.execute(
                "SELECT * FROM cards WHERE id = ?", (card_id,)
            ).fetchone()
            if not row:
                return None
            deck_names_map, deck_ids_map = fetch_card_decks(conn, [card_id])
            c_dict = dict(row)
            c_dict["deck_names"] = deck_names_map.get(card_id, [])
            c_dict["deck_ids"] = deck_ids_map.get(card_id, [])
            return CardRow(**c_dict)

        return self.adapter.transaction(_tx)

    def list(
        self, scope: CardScope, search: str = "", page: int = 1, limit: int = 50
    ) -> Tuple[List[CardRow], int]:
        page = max(1, page)
        limit = max(1, limit)
        offset = (page - 1) * limit

        params: list[Any] = []
        distinct = False
        if scope.get("deck_id"):
            from_clause = "FROM cards c JOIN card_decks cd ON c.id = cd.card_id"
            where_parts = ["cd.deck_id = ?"]
            params.append(scope["deck_id"])
        elif scope.get("folder_id"):
            distinct = True
            from_clause = (
                "FROM cards c "
                "JOIN card_decks cd ON c.id = cd.card_id "
                "JOIN deck_folders df ON cd.deck_id = df.deck_id"
            )
            where_parts = ["df.folder_id = ?"]
            params.append(scope["folder_id"])
        elif scope.get("exam_id"):
            distinct = True
            from_clause = "FROM cards c JOIN card_decks cd ON c.id = cd.card_id"
            where_parts = [f"cd.deck_id IN ({EXAM_DECKS_SUBQUERY})"]
            params.extend([scope["exam_id"], scope["exam_id"]])
        else:
            from_clause = "FROM cards c"
            where_parts = []

        if search:
            escaped = f"%{escape_like(search)}%"
            where_parts.append(
                "(c.front LIKE ? ESCAPE '\\' OR c.back LIKE ? ESCAPE '\\')"
            )
            params.extend([escaped, escaped])

        where_sql = f" WHERE {' AND '.join(where_parts)}" if where_parts else ""
        count_expr = "COUNT(DISTINCT c.id)" if distinct else "COUNT(*)"
        select_prefix = "SELECT DISTINCT c.*" if distinct else "SELECT c.*"

        count_query = f"SELECT {count_expr} AS total {from_clause}{where_sql}"
        list_query = f"{select_prefix} {from_clause}{where_sql} ORDER BY c.id DESC LIMIT ? OFFSET ?"

        def _tx(conn):
            total_row = conn.execute(count_query, tuple(params)).fetchone()
            total = total_row["total"] if total_row else 0
            cards = conn.execute(list_query, tuple(params + [limit, offset])).fetchall()
            card_ids = [c["id"] for c in cards]
            deck_names_map, deck_ids_map = fetch_card_decks(conn, card_ids)
            return cards, total, deck_names_map, deck_ids_map

        cards, total, deck_names_map, deck_ids_map = self.adapter.transaction(_tx)

        card_list = []
        for c in cards:
            c_dict = dict(c)
            c_dict["deck_names"] = deck_names_map.get(c["id"], [])
            c_dict["deck_ids"] = deck_ids_map.get(c["id"], [])
            card_list.append(CardRow(**c_dict))

        return card_list, total

    def add(
        self, front: str, back: str, card_type: str, deck_ids: List[int]
    ) -> Tuple[int, bool]:
        front_stripped = self._validate_front(front)
        if not front_stripped:
            raise ValueError("正面不能為空。")
        back_stripped = back.strip()
        ct = card_type if card_type in ("recognize", "spell") else "recognize"

        def _tx(conn):
            cur = conn.cursor()
            existing = cur.execute(
                "SELECT id, back, card_type FROM cards WHERE front = ?",
                (front_stripped,),
            ).fetchone()
            now_str = self.time.format_iso(self.time.now_utc())

            if existing:
                merged_back = existing["back"] + "\n\n" + back_stripped
                new_type = self._merged_card_type(existing["card_type"], ct)
                cur.execute(
                    "UPDATE cards SET back = ?, card_type = ? WHERE id = ?",
                    (merged_back, new_type, existing["id"]),
                )
                card_id = existing["id"]
                merged = True
            else:
                cur.execute(
                    """
                    INSERT INTO cards (front, back, next_review, state, step, stability, difficulty, last_review, reps, lapses, card_type)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        front_stripped,
                        back_stripped,
                        now_str,
                        0,
                        0,
                        None,
                        None,
                        None,
                        0,
                        0,
                        ct,
                    ),
                )
                card_id = cur.lastrowid
                merged = False

            if deck_ids:
                try:
                    cur.executemany(
                        "INSERT OR IGNORE INTO card_decks (card_id, deck_id) VALUES (?, ?)",
                        [(card_id, did) for did in deck_ids],
                    )
                except sqlite3.IntegrityError:
                    raise ValueError("所選牌組不存在或已被刪除！")
            return card_id, merged

        return self.adapter.transaction(_tx)

    def update(
        self, card_id: int, front: str, back: str, card_type: str, deck_ids: List[int]
    ) -> None:
        front_stripped = self._validate_front(front)
        if not front_stripped:
            raise ValueError("正面不能為空。")
        ct = card_type if card_type in ("recognize", "spell") else "recognize"

        def _tx(conn):
            cur = conn.cursor()
            conflict = cur.execute(
                "SELECT id FROM cards WHERE front = ? AND id != ?",
                (front_stripped, card_id),
            ).fetchone()
            if conflict:
                raise ValueError(
                    f"單字「{front_stripped}」已存在於其他卡片中，無法使用重複正面。"
                )

            cur.execute(
                """
                UPDATE cards SET front = ?, back = ?, card_type = ? WHERE id = ?
                """,
                (
                    front_stripped,
                    back.strip(),
                    ct,
                    card_id,
                ),
            )
            if cur.rowcount == 0:
                raise ValueError("找不到該記憶卡！")

            cur.execute("DELETE FROM card_decks WHERE card_id = ?", (card_id,))
            if deck_ids:
                try:
                    cur.executemany(
                        "INSERT OR IGNORE INTO card_decks (card_id, deck_id) VALUES (?, ?)",
                        [(card_id, did) for did in deck_ids],
                    )
                except sqlite3.IntegrityError:
                    raise ValueError("所選牌組不存在或已被刪除！")

        self.adapter.transaction(_tx)

    def delete(self, card_id: int) -> None:
        def _tx(conn):
            conn.execute("DELETE FROM card_decks WHERE card_id = ?", (card_id,))
            conn.execute("DELETE FROM cards WHERE id = ?", (card_id,))

        self.adapter.transaction(_tx)

    def import_csv(
        self, csv_text: str, deck_ids: List[int], card_type: str
    ) -> Tuple[int, int]:
        ct = card_type if card_type in ("recognize", "spell") else "recognize"

        if len(csv_text) > self.CSV_MAX_SIZE:
            raise ValueError(f"CSV 內容過大（最大 {self.CSV_MAX_SIZE // 1024}KB）")

        stripped = csv_text.strip()
        if not stripped:
            return 0, 0

        lines = stripped.split("\n")
        if len(lines) > self.CSV_MAX_ROWS:
            raise ValueError(f"CSV 行數過多（最多 {self.CSV_MAX_ROWS} 行）")

        try:
            reader = csv.reader(io.StringIO(stripped))
            parsed_rows: list[tuple[str, str]] = []
            for row in reader:
                if not row or len(row) < 2:
                    continue
                front = self._validate_front(row[0])
                back = row[1].strip()
                if not front or not back:
                    continue
                parsed_rows.append((front, back))
        except csv.Error as e:
            raise ValueError(f"CSV 格式解析失敗：{str(e)}")

        if not parsed_rows:
            return 0, 0

        unique_fronts = list(dict.fromkeys(front for front, _ in parsed_rows))

        def _tx(conn):
            cur = conn.cursor()
            existing_map: dict[str, dict[str, Any]] = {}
            for batch in chunked(unique_fronts):
                placeholders = ",".join("?" for _ in batch)
                rows = cur.execute(
                    f"SELECT id, front, back, card_type FROM cards WHERE front IN ({placeholders})",
                    tuple(batch),
                ).fetchall()
                for row in rows:
                    existing_map[row["front"]] = {
                        "id": row["id"],
                        "back": row["back"],
                        "card_type": row["card_type"],
                    }

            imported_count = 0
            merged_count = 0
            now_str = self.time.format_iso(self.time.now_utc())
            touched_card_ids: set[int] = set()

            for front, back in parsed_rows:
                existing = existing_map.get(front)
                if existing:
                    merged_back = existing["back"] + "\n\n" + back
                    new_card_type = self._merged_card_type(existing["card_type"], ct)
                    cur.execute(
                        "UPDATE cards SET back = ?, card_type = ? WHERE id = ?",
                        (merged_back, new_card_type, existing["id"]),
                    )
                    existing["back"] = merged_back
                    existing["card_type"] = new_card_type
                    card_id = existing["id"]
                    merged_count += 1
                else:
                    cur.execute(
                        """
                        INSERT INTO cards (front, back, next_review, state, step, stability, difficulty, last_review, reps, lapses, card_type)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (front, back, now_str, 0, 0, None, None, None, 0, 0, ct),
                    )
                    card_id = cur.lastrowid
                    existing_map[front] = {
                        "id": card_id,
                        "back": back,
                        "card_type": ct,
                    }
                    imported_count += 1

                touched_card_ids.add(card_id)

            if deck_ids and touched_card_ids:
                links = [(cid, did) for cid in touched_card_ids for did in deck_ids]
                try:
                    cur.executemany(
                        "INSERT OR IGNORE INTO card_decks (card_id, deck_id) VALUES (?, ?)",
                        links,
                    )
                except sqlite3.IntegrityError:
                    raise ValueError("所選牌組不存在或已被刪除！")

            return imported_count, merged_count

        return self.adapter.transaction(_tx)

    def get_card_state(self, card_id: int) -> CardState | None:
        rows = self.adapter.execute("SELECT * FROM cards WHERE id = ?", (card_id,))
        if not rows:
            return None
        r = rows[0]
        return CardState(
            id=r["id"],
            state=r["state"] or 0,
            step=r["step"] or 0,
            stability=r["stability"],
            difficulty=r["difficulty"],
            last_review=self.time.parse_iso(r["last_review"])
            if r["last_review"]
            else None,
            due=self.time.parse_iso(r["next_review"]) if r["next_review"] else None,
            reps=r["reps"] or 0,
            lapses=r["lapses"] or 0,
        )

    def get_review_request(self, request_id: str) -> tuple[int, str] | None:
        rows = self.adapter.execute(
            """
            SELECT rr.card_id, c.next_review
            FROM review_requests rr
            JOIN cards c ON c.id = rr.card_id
            WHERE rr.request_id = ?
            """,
            (request_id,),
        )
        if not rows:
            return None
        return rows[0]["card_id"], rows[0]["next_review"]

    def save_review_with_log(
        self,
        card_id: int,
        review: ScheduledReview,
        reps: int,
        lapses: int,
        review_time: datetime,
        rating: int,
        previous_state: int,
        duration: int = 0,
        request_id: str | None = None,
    ) -> bool:
        """Atomically persist a card's schedule and its matching review log."""

        def _tx(conn):
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            if request_id:
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO review_requests
                        (request_id, card_id, created_at)
                    VALUES (?, ?, ?)
                    """,
                    (request_id, card_id, self.time.format_iso(review_time)),
                )
                if cursor.rowcount == 0:
                    existing_req = conn.execute(
                        "SELECT card_id FROM review_requests WHERE request_id = ?",
                        (request_id,),
                    ).fetchone()
                    if existing_req and existing_req["card_id"] != card_id:
                        raise ValueError("request_id 已被其他卡片使用。")
                    return False
            current = conn.execute(
                "SELECT reps FROM cards WHERE id=?", (card_id,)
            ).fetchone()
            if current is not None and not current["reps"]:
                setting = conn.execute(
                    "SELECT value FROM settings WHERE key='daily_new_limit'"
                ).fetchone()
                try:
                    limit = int(setting["value"]) if setting else 0
                except (TypeError, ValueError):
                    limit = 0
                if limit > 0:
                    day_start = self.time.day_cutoff_utc() - timedelta(days=1)
                    learned = conn.execute(
                        """SELECT COUNT(DISTINCT card_id) FROM revlog
                           WHERE review_state=0 AND review_time >= ?
                           AND id > CAST(COALESCE((SELECT value FROM settings
                               WHERE key='learning_reset_revlog_id'), '0') AS INTEGER)""",
                        (self.time.format_iso(day_start),),
                    ).fetchone()[0]
                    if learned >= limit:
                        raise DailyNewLimitReached(
                            "今日新卡額度已用完，請重新載入學習清單。"
                        )
            cursor = conn.execute(
                """
                UPDATE cards
                SET state = ?, step = ?, stability = ?, difficulty = ?,
                    last_review = ?, next_review = ?, reps = ?, lapses = ?
                WHERE id = ?
                """,
                (
                    review.state,
                    review.step,
                    review.stability,
                    review.difficulty,
                    self.time.format_iso(review.last_review),
                    self.time.format_iso(review.next_review),
                    reps,
                    lapses,
                    card_id,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"Card not found: {card_id}")
            conn.execute(
                """
                INSERT INTO revlog
                    (card_id, review_time, review_rating, review_state, review_duration)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    card_id,
                    self.time.format_iso(review_time),
                    rating,
                    previous_state,
                    duration,
                ),
            )
            return True

        return self.adapter.transaction(_tx)
