# schedulers/exam_scheduler.py
from __future__ import annotations

import csv
import io
import logging
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from adapters.sql_helpers import (
    EXAM_DECKS_SUBQUERY,
    chunked,
    count_learned_since,
    fetch_card_decks,
)
from domain.models import (
    CardRow,
    DeckRow,
    DueCards,
    Exam,
    ExamScope,
    FolderWithDecks,
    SchedulePlan,
)
from domain.protocols import (
    CardRepo,
    DatabaseAdapter,
    FolderDeckRepo,
    SettingsRepo,
    TimeProvider,
)
from schedulers.distribution import (
    compute_exam_distribution_window,
    schedule_card_batch,
)

logger = logging.getLogger(__name__)

_ACTIVE_EXAM_DECKS_CTE = """
WITH active_exam_decks AS (
    SELECT ed.deck_id
    FROM exam_decks ed
    JOIN exams e ON e.id = ed.exam_id
    WHERE e.date > ? AND e.processed = 0
    UNION
    SELECT df.deck_id
    FROM deck_folders df
    JOIN exam_folders ef ON df.folder_id = ef.folder_id
    JOIN exams e ON e.id = ef.exam_id
    WHERE e.date > ? AND e.processed = 0
)
"""


class ExamSchedulerImpl:
    CSV_MAX_SIZE = 1024 * 1024  # 1MB
    CSV_MAX_ROWS = 10000

    def __init__(
        self,
        adapter: DatabaseAdapter,
        card_repo: CardRepo,
        folder_deck_repo: FolderDeckRepo,
        settings_repo: SettingsRepo,
        time_provider: TimeProvider,
    ):
        self.adapter = adapter
        self.card_repo = card_repo
        self.folder_deck_repo = folder_deck_repo
        self.settings_repo = settings_repo
        self.time = time_provider

    @staticmethod
    def _normalize_limit(daily_new_limit: int | None) -> int:
        try:
            limit_val = int(daily_new_limit) if daily_new_limit is not None else 0
        except (TypeError, ValueError):
            return 0
        return max(0, limit_val)

    def _get_learned_today_count(self, conn: Any, day_cutoff_utc: datetime) -> int:
        day_start_utc = day_cutoff_utc - timedelta(days=1)
        return count_learned_since(conn, self.time.format_iso(day_start_utc))

    @staticmethod
    def _rows_to_card_rows(
        rows: list[Any],
        deck_names_map: dict[int, list[str]],
        deck_ids_map: dict[int, list[int]],
    ) -> list[CardRow]:
        result: list[CardRow] = []
        for r in rows:
            c_dict = dict(r)
            c_dict["deck_names"] = deck_names_map.get(r["id"], [])
            c_dict["deck_ids"] = deck_ids_map.get(r["id"], [])
            result.append(CardRow(**c_dict))
        return result

    def _fetch_due_bundle(
        self,
        conn: Any,
        *,
        cte_sql: str,
        cte_params: tuple[Any, ...],
        from_clause: str,
        scope_where: str,
        scope_params: tuple[Any, ...],
        now_str: str,
        day_cutoff_str: str,
        allow_new: bool,
        remaining_new: int | None,
        distinct_rows: bool,
    ) -> tuple[
        list[Any],
        list[Any],
        dict[int, list[str]],
        dict[int, list[int]],
        datetime | None,
    ]:
        select_prefix = "SELECT DISTINCT c.*" if distinct_rows else "SELECT c.*"
        if allow_new:
            new_sql = f"""
                {cte_sql}
                {select_prefix} {from_clause}
                WHERE {scope_where}
                  AND (c.reps = 0 OR c.reps IS NULL)
                  AND c.next_review <= ?
                ORDER BY c.next_review ASC, c.id ASC
            """
            new_params = cte_params + scope_params + (now_str,)
            if remaining_new is not None:
                new_sql += " LIMIT ?"
                new_params += (remaining_new,)
            new_rows = conn.execute(new_sql, new_params).fetchall()
        else:
            new_rows = []

        due_rows = conn.execute(
            f"""
            {cte_sql}
            {select_prefix} {from_clause}
            WHERE {scope_where}
              AND c.reps > 0
              AND (
                  (c.state IN (1, 3) AND c.next_review <= ?)
                  OR ((c.state NOT IN (1, 3) OR c.state IS NULL)
                      AND c.next_review <= ?)
              )
            ORDER BY c.next_review ASC, c.id ASC
            """,
            cte_params + scope_params + (now_str, day_cutoff_str),
        ).fetchall()

        if allow_new:
            future_type_filter = (
                "((c.reps > 0 AND c.state IN (1, 3)) OR (c.reps = 0 OR c.reps IS NULL))"
            )
        else:
            future_type_filter = "(c.reps > 0 AND c.state IN (1, 3))"

        next_due_row = conn.execute(
            f"""
            {cte_sql}
            SELECT MIN(c.next_review) AS next_due {from_clause}
            WHERE {scope_where}
              AND c.next_review > ? AND c.next_review <= ?
              AND {future_type_filter}
            """,
            cte_params + scope_params + (now_str, day_cutoff_str),
        ).fetchone()

        selected_ids = [r["id"] for r in new_rows] + [r["id"] for r in due_rows]
        deck_names_map, deck_ids_map = fetch_card_decks(conn, selected_ids)
        next_due_dt = (
            self.time.parse_iso(next_due_row["next_due"])
            if next_due_row and next_due_row["next_due"]
            else None
        )
        return new_rows, due_rows, deck_names_map, deck_ids_map, next_due_dt

    def get_earliest_exam_cutoff(
        self, card_id: int, now: datetime | None = None, conn: Any = None
    ) -> datetime | None:
        """Get the earliest exam cutoff for a card (for FSRS exam capping)."""
        now_str = self.time.format_iso(now or self.time.now_utc())
        sql = """
            SELECT MIN(e.date) AS min_date
            FROM exams e
            WHERE e.date > ? AND e.processed = 0
              AND (
                e.id IN (
                    SELECT ed.exam_id FROM exam_decks ed
                    JOIN card_decks cd ON cd.deck_id = ed.deck_id
                    WHERE cd.card_id = ?
                )
                OR e.id IN (
                    SELECT ef.exam_id FROM exam_folders ef
                    JOIN deck_folders df ON df.folder_id = ef.folder_id
                    JOIN card_decks cd ON cd.deck_id = df.deck_id
                    WHERE cd.card_id = ?
                )
              )
        """
        if conn is not None:
            row = conn.execute(sql, (now_str, card_id, card_id)).fetchone()
            return (
                self.time.parse_iso(row["min_date"])
                if row and row["min_date"]
                else None
            )
        rows = self.adapter.execute(sql, (now_str, card_id, card_id))
        if rows and rows[0]["min_date"]:
            return self.time.parse_iso(rows[0]["min_date"])
        return None

    def _preload_earliest_exam_by_card(
        self, cur: Any, card_ids: list[int], now_str: str
    ) -> dict[int, datetime]:
        if not card_ids:
            return {}
        deck_exam_rows = cur.execute(
            """
            SELECT ed.deck_id, e.date AS exam_date
            FROM exams e
            JOIN exam_decks ed ON e.id = ed.exam_id
            WHERE e.date > ? AND e.processed = 0
            UNION ALL
            SELECT df.deck_id, e.date AS exam_date
            FROM exams e
            JOIN exam_folders ef ON e.id = ef.exam_id
            JOIN deck_folders df ON df.folder_id = ef.folder_id
            WHERE e.date > ? AND e.processed = 0
            """,
            (now_str, now_str),
        ).fetchall()

        deck_earliest: dict[int, datetime] = {}
        for row in deck_exam_rows:
            dt = self.time.parse_iso(row["exam_date"])
            if not dt:
                continue
            did = row["deck_id"]
            if did not in deck_earliest or dt < deck_earliest[did]:
                deck_earliest[did] = dt

        if not deck_earliest:
            return {}

        card_earliest: dict[int, datetime] = {}
        for batch in chunked(card_ids):
            placeholders = ",".join("?" for _ in batch)
            # Placeholders contains only "?" tokens.
            links = cur.execute(
                f"SELECT card_id, deck_id FROM card_decks WHERE card_id IN ({placeholders})",  # nosec B608
                tuple(batch),
            ).fetchall()
            for link in links:
                did = link["deck_id"]
                if did not in deck_earliest:
                    continue
                cid = link["card_id"]
                dt = deck_earliest[did]
                if cid not in card_earliest or dt < card_earliest[cid]:
                    card_earliest[cid] = dt
        return card_earliest

    def distribute(
        self,
        exam_id: int,
        card_ids: list[int] | None = None,
        now: datetime | None = None,
        conn: Any = None,
        enforce_card_limit: bool = True,
    ) -> list[SchedulePlan]:
        if now is None:
            now = self.time.now_utc()

        def _tx(c):
            cur = c.cursor()
            exam = cur.execute(
                "SELECT date FROM exams WHERE id = ?", (exam_id,)
            ).fetchone()
            if not exam:
                return []

            exam_date = self.time.parse_iso(exam["date"])
            if not exam_date or exam_date <= now:
                return []

            if card_ids is not None and len(card_ids) > 0:
                if enforce_card_limit and len(card_ids) > 10000:
                    raise ValueError("card_ids 數量過大（最多 10000）")
                rows = []
                for batch in chunked(card_ids):
                    placeholders = ",".join("?" for _ in batch)
                    rows.extend(
                        # Placeholders contains only "?" tokens.
                        cur.execute(
                            f"""
                            SELECT id, reps, next_review FROM cards
                            WHERE id IN ({placeholders})
                            """,  # nosec B608
                            tuple(batch),
                        ).fetchall()
                    )
            else:
                rows = cur.execute(
                    """
                    SELECT DISTINCT c.id, c.reps, c.next_review
                    FROM cards c
                    INNER JOIN card_decks cd ON c.id = cd.card_id
                    INNER JOIN exam_decks ed ON cd.deck_id = ed.deck_id
                    WHERE ed.exam_id = ?
                    UNION
                    SELECT DISTINCT c.id, c.reps, c.next_review
                    FROM cards c
                    INNER JOIN card_decks cd ON c.id = cd.card_id
                    INNER JOIN deck_folders df ON cd.deck_id = df.deck_id
                    INNER JOIN exam_folders ef ON df.folder_id = ef.folder_id
                    WHERE ef.exam_id = ?
                    """,
                    (exam_id, exam_id),
                ).fetchall()

            if not rows:
                return []

            now_str = self.time.format_iso(now)
            card_earliest = self._preload_earliest_exam_by_card(
                cur, [r["id"] for r in rows], now_str
            )

            new_card_ids: list[int] = []
            late_card_ids: list[int] = []

            for r in rows:
                # A later exam must never overwrite the schedule created for
                # an earlier active exam that contains this card.
                earliest_date = card_earliest.get(r["id"])
                if earliest_date and earliest_date < exam_date:
                    continue

                reps = r["reps"] or 0
                next_review = (
                    self.time.parse_iso(r["next_review"]) if r["next_review"] else None
                )
                if reps == 0:
                    new_card_ids.append(r["id"])
                elif next_review and next_review > exam_date:
                    late_card_ids.append(r["id"])

            if not new_card_ids and not late_card_ids:
                return []

            days_for_new, cap_date = compute_exam_distribution_window(
                exam_date, now, self.time
            )

            new_updates, new_plans = schedule_card_batch(
                new_card_ids,
                now,
                days_for_new,
                cap_date,
                self.time,
                zero_jitter_on_day_zero=True,
            )
            late_updates, late_plans = schedule_card_batch(
                late_card_ids,
                now,
                days_for_new,
                cap_date,
                self.time,
                zero_jitter_on_day_zero=False,
            )

            updates = new_updates + late_updates
            plans = new_plans + late_plans
            if updates:
                cur.executemany(
                    "UPDATE cards SET next_review = ? WHERE id = ?", updates
                )

            return plans

        if conn is not None:
            return _tx(conn)
        return self.adapter.transaction(_tx)

    def get_due_cards(
        self, scope: ExamScope, now: datetime, daily_new_limit: int
    ) -> DueCards:
        if scope.get("deck_id"):
            from_clause = "FROM cards c JOIN card_decks cd ON c.id = cd.card_id"
            scope_where = "cd.deck_id = ?"
            scope_params: tuple[Any, ...] = (scope["deck_id"],)
        elif scope.get("folder_id"):
            from_clause = (
                "FROM cards c "
                "JOIN card_decks cd ON c.id = cd.card_id "
                "JOIN deck_folders df ON cd.deck_id = df.deck_id"
            )
            scope_where = "df.folder_id = ?"
            scope_params = (scope["folder_id"],)
        elif scope.get("exam_id"):
            from_clause = "FROM cards c JOIN card_decks cd ON c.id = cd.card_id"
            scope_where = f"cd.deck_id IN ({EXAM_DECKS_SUBQUERY})"
            scope_params = (scope["exam_id"], scope["exam_id"])
        else:
            return DueCards(new_cards=[], due_cards=[])

        now_str = self.time.format_iso(now)
        day_cutoff_utc = self.time.day_cutoff_utc(now)
        day_cutoff_str = self.time.format_iso(day_cutoff_utc)
        limit_val = self._normalize_limit(daily_new_limit)

        def _tx(conn):
            remaining_new: int | None = None
            if limit_val > 0:
                learned_today = self._get_learned_today_count(conn, day_cutoff_utc)
                remaining_new = max(0, limit_val - learned_today)

            allow_new = remaining_new is None or remaining_new > 0
            return self._fetch_due_bundle(
                conn,
                cte_sql="",
                cte_params=(),
                from_clause=from_clause,
                scope_where=scope_where,
                scope_params=scope_params,
                now_str=now_str,
                day_cutoff_str=day_cutoff_str,
                allow_new=allow_new,
                remaining_new=remaining_new,
                distinct_rows=True,
            )

        new_rows, due_rows, deck_names_map, deck_ids_map, next_due_dt = (
            self.adapter.transaction(_tx, immediate=False)
        )
        new_cards = self._rows_to_card_rows(new_rows, deck_names_map, deck_ids_map)
        due_cards = self._rows_to_card_rows(due_rows, deck_names_map, deck_ids_map)
        next_due_at_str = self.time.format_iso(next_due_dt) if next_due_dt else None
        return DueCards(
            new_cards=new_cards, due_cards=due_cards, next_due_at=next_due_at_str
        )

    def get_today_cards(
        self, only_exams: bool, now: datetime, daily_new_limit: int
    ) -> DueCards:
        now_str = self.time.format_iso(now)
        day_cutoff_utc = self.time.day_cutoff_utc(now)
        day_cutoff_str = self.time.format_iso(day_cutoff_utc)
        limit_val = self._normalize_limit(daily_new_limit)

        in_any_deck = "EXISTS (SELECT 1 FROM card_decks cd WHERE cd.card_id = c.id)"
        in_exam_deck = (
            "EXISTS (SELECT 1 FROM card_decks cd "
            "JOIN active_exam_decks aed ON cd.deck_id = aed.deck_id "
            "WHERE cd.card_id = c.id)"
        )
        scope_filter = in_exam_deck if only_exams else f"NOT {in_exam_deck}"

        def _tx(conn):
            remaining_scope: int | None = None
            if limit_val > 0:
                learned_today = self._get_learned_today_count(conn, day_cutoff_utc)
                remaining_total = max(0, limit_val - learned_today)
                if only_exams:
                    remaining_scope = remaining_total
                else:
                    # Static internal SQL fragments and bound parameters only.
                    exam_new_row = conn.execute(
                        f"""
                        {_ACTIVE_EXAM_DECKS_CTE}
                        SELECT COUNT(*) AS cnt FROM cards c
                        WHERE {in_any_deck} AND {in_exam_deck}
                          AND (c.reps = 0 OR c.reps IS NULL)
                          AND (c.next_review IS NULL OR c.next_review = '' OR c.next_review <= ?)
                        """,  # nosec B608
                        (now_str, now_str, now_str),
                    ).fetchone()
                    exam_new_count = exam_new_row["cnt"] if exam_new_row else 0
                    remaining_scope = max(0, remaining_total - exam_new_count)

            allow_new = remaining_scope is None or remaining_scope > 0
            return self._fetch_due_bundle(
                conn,
                cte_sql=_ACTIVE_EXAM_DECKS_CTE,
                cte_params=(now_str, now_str),
                from_clause="FROM cards c",
                scope_where=f"{in_any_deck} AND {scope_filter}",
                scope_params=(),
                now_str=now_str,
                day_cutoff_str=day_cutoff_str,
                allow_new=allow_new,
                remaining_new=remaining_scope,
                distinct_rows=False,
            )

        new_rows, due_rows, deck_names_map, deck_ids_map, next_due_dt = (
            self.adapter.transaction(_tx, immediate=False)
        )
        new_cards = self._rows_to_card_rows(new_rows, deck_names_map, deck_ids_map)
        due_cards = self._rows_to_card_rows(due_rows, deck_names_map, deck_ids_map)
        next_due_at_str = self.time.format_iso(next_due_dt) if next_due_dt else None
        return DueCards(
            new_cards=new_cards, due_cards=due_cards, next_due_at=next_due_at_str
        )

    def get_today_summary_stats(
        self, now: datetime, daily_new_limit: int
    ) -> dict[str, int]:
        now_str = self.time.format_iso(now)
        day_cutoff_utc = self.time.day_cutoff_utc(now)
        day_cutoff_str = self.time.format_iso(day_cutoff_utc)
        limit_val = self._normalize_limit(daily_new_limit)

        ready_new = "(reps = 0 OR reps IS NULL) AND (next_review IS NULL OR next_review = '' OR next_review <= ?)"
        is_due = (
            "reps > 0 AND ((state IN (1, 3) AND next_review <= ?) "
            "OR ((state NOT IN (1, 3) OR state IS NULL) AND next_review <= ?))"
        )

        def _tx(conn):
            remaining_new: int | None = None
            if limit_val > 0:
                learned_today = self._get_learned_today_count(conn, day_cutoff_utc)
                remaining_new = max(0, limit_val - learned_today)

            # Static internal SQL fragments and bound parameters only.
            row = conn.execute(
                f"""
                {_ACTIVE_EXAM_DECKS_CTE},
                candidate_cards AS (
                    SELECT
                        c.reps,
                        c.state,
                        c.next_review,
                        EXISTS (
                            SELECT 1 FROM card_decks cd
                            JOIN active_exam_decks aed ON cd.deck_id = aed.deck_id
                            WHERE cd.card_id = c.id
                        ) AS is_exam
                    FROM cards c
                    WHERE EXISTS (SELECT 1 FROM card_decks cd WHERE cd.card_id = c.id)
                      AND c.next_review <= ?
                )
                SELECT
                    COALESCE(SUM(CASE WHEN is_exam AND {ready_new} THEN 1 ELSE 0 END), 0) AS exam_new_raw,
                    COALESCE(SUM(CASE WHEN NOT is_exam AND {ready_new} THEN 1 ELSE 0 END), 0) AS general_new_raw,
                    COALESCE(SUM(CASE WHEN is_exam AND {is_due} THEN 1 ELSE 0 END), 0) AS exam_due_count,
                    COALESCE(SUM(CASE WHEN NOT is_exam AND {is_due} THEN 1 ELSE 0 END), 0) AS general_due_count
                FROM candidate_cards
                """,  # nosec B608
                (
                    now_str,
                    now_str,
                    day_cutoff_str,
                    now_str,
                    now_str,
                    now_str,
                    day_cutoff_str,
                    now_str,
                    day_cutoff_str,
                ),
            ).fetchone()
            return row, remaining_new

        row, remaining_new = self.adapter.transaction(_tx, immediate=False)
        exam_new_raw = row["exam_new_raw"] if row else 0
        general_new_raw = row["general_new_raw"] if row else 0
        exam_due_count = row["exam_due_count"] if row else 0
        general_due_count = row["general_due_count"] if row else 0

        if remaining_new is not None:
            exam_new_count = min(exam_new_raw, remaining_new)
            general_new_count = min(
                general_new_raw, max(0, remaining_new - exam_new_count)
            )
        else:
            exam_new_count = exam_new_raw
            general_new_count = general_new_raw

        exam_total = exam_new_count + exam_due_count
        general_total = general_new_count + general_due_count
        return {
            "exam_new_count": exam_new_count,
            "exam_due_count": exam_due_count,
            "exam_total": exam_total,
            "general_new_count": general_new_count,
            "general_due_count": general_due_count,
            "general_total": general_total,
            "today_total": exam_total + general_total,
        }

    def process_expired(self, now: datetime) -> list[SchedulePlan]:
        now_str = self.time.format_iso(now)
        has_expired = self.adapter.execute(
            "SELECT EXISTS(SELECT 1 FROM exams WHERE processed = 0 AND date <= ?) AS has_exp",
            (now_str,),
        )
        if not has_expired or not has_expired[0]["has_exp"]:
            return []

        def _tx(conn):
            cur = conn.cursor()
            expired = cur.execute(
                "SELECT id FROM exams WHERE date <= ? AND processed = 0", (now_str,)
            ).fetchall()
            if not expired:
                return []

            expired_ids = [row["id"] for row in expired]
            remaining_decks: set[int] = set()
            for batch in chunked(expired_ids):
                placeholders = ",".join("?" for _ in batch)
                # Placeholders contains only "?" tokens.
                deck_rows = cur.execute(
                    f"""
                    SELECT deck_id FROM exam_decks WHERE exam_id IN ({placeholders})
                    UNION
                    SELECT df.deck_id FROM deck_folders df
                    JOIN exam_folders ef ON df.folder_id = ef.folder_id
                    WHERE ef.exam_id IN ({placeholders})
                    """,  # nosec B608
                    tuple(batch) + tuple(batch),
                ).fetchall()
                remaining_decks.update(d["deck_id"] for d in deck_rows)

                # Placeholders contains only "?" tokens.
                cur.execute(
                    f"UPDATE exams SET processed = 1 WHERE id IN ({placeholders})",  # nosec B608
                    tuple(batch),
                )

            all_plans: list[SchedulePlan] = []
            if remaining_decks:
                upcoming = cur.execute(
                    "SELECT id FROM exams WHERE date > ? AND processed = 0 ORDER BY date ASC",
                    (now_str,),
                ).fetchall()
                for u_row in upcoming:
                    if not remaining_decks:
                        break
                    u_id = u_row["id"]
                    u_decks = cur.execute(EXAM_DECKS_SUBQUERY, (u_id, u_id)).fetchall()
                    u_deck_ids = [d["deck_id"] for d in u_decks]

                    overlap = [d for d in u_deck_ids if d in remaining_decks]
                    if overlap:
                        card_id_set: set[int] = set()
                        for batch in chunked(overlap):
                            placeholders = ",".join("?" for _ in batch)
                            # Placeholders contains only "?" tokens.
                            card_rows = cur.execute(
                                f"""
                                SELECT DISTINCT card_id FROM card_decks
                                WHERE deck_id IN ({placeholders})
                                """,  # nosec B608
                                tuple(batch),
                            ).fetchall()
                            card_id_set.update(c["card_id"] for c in card_rows)
                        card_ids = sorted(card_id_set)
                        if card_ids:
                            plans = self.distribute(
                                u_id,
                                card_ids,
                                now,
                                conn=conn,
                                enforce_card_limit=False,
                            )
                            all_plans.extend(plans)
                        for d in overlap:
                            remaining_decks.discard(d)

            return all_plans

        return self.adapter.transaction(_tx)

    def get_all_exams(self, active_only: bool = False) -> list[Exam]:
        now = self.time.now_utc()
        now_str = self.time.format_iso(now)

        def _tx(conn):
            if active_only:
                exams = conn.execute(
                    "SELECT * FROM exams WHERE processed = 0 AND date > ? ORDER BY date ASC",
                    (now_str,),
                ).fetchall()
            else:
                exams = conn.execute("SELECT * FROM exams ORDER BY date ASC").fetchall()

            if not exams:
                return [], [], [], []

            exam_ids = [e["id"] for e in exams]
            exam_deck_rows: list[Any] = []
            exam_folder_rows: list[Any] = []
            stats_rows: list[Any] = []

            for batch in chunked(exam_ids):
                placeholders = ",".join("?" for _ in batch)
                batch_params = tuple(batch)
                # Placeholders contains only "?" tokens across all three queries.
                exam_deck_rows.extend(
                    conn.execute(
                        f"""
                        SELECT ed.exam_id, d.id, d.name
                        FROM exam_decks ed
                        JOIN decks d ON d.id = ed.deck_id
                        WHERE ed.exam_id IN ({placeholders})
                        ORDER BY d.id
                        """,  # nosec B608
                        batch_params,
                    ).fetchall()
                )
                exam_folder_rows.extend(
                    conn.execute(
                        f"""
                        SELECT ef.exam_id, f.id, f.name
                        FROM exam_folders ef
                        JOIN folders f ON f.id = ef.folder_id
                        WHERE ef.exam_id IN ({placeholders})
                        ORDER BY f.id
                        """,  # nosec B608
                        batch_params,
                    ).fetchall()
                )
                stats_rows.extend(
                    conn.execute(
                        f"""
                        SELECT exam_cards.exam_id,
                               COUNT(*) AS total_cards,
                               COALESCE(SUM(CASE WHEN c.reps > 0 THEN 1 ELSE 0 END), 0) AS learned_cards
                        FROM (
                            SELECT ed.exam_id, cd.card_id
                            FROM exam_decks ed
                            JOIN card_decks cd ON cd.deck_id = ed.deck_id
                            WHERE ed.exam_id IN ({placeholders})
                            UNION
                            SELECT ef.exam_id, cd.card_id
                            FROM exam_folders ef
                            JOIN deck_folders df ON df.folder_id = ef.folder_id
                            JOIN card_decks cd ON cd.deck_id = df.deck_id
                            WHERE ef.exam_id IN ({placeholders})
                        ) AS exam_cards
                        JOIN cards c ON c.id = exam_cards.card_id
                        GROUP BY exam_cards.exam_id
                        """,  # nosec B608
                        batch_params + batch_params,
                    ).fetchall()
                )

            return exams, exam_deck_rows, exam_folder_rows, stats_rows

        exams, exam_deck_rows, exam_folder_rows, stats_rows = self.adapter.transaction(
            _tx, immediate=False
        )

        decks_by_exam: dict[int, list[DeckRow]] = {}
        for d in exam_deck_rows:
            decks_by_exam.setdefault(d["exam_id"], []).append(
                DeckRow(id=d["id"], name=d["name"])
            )

        folders_by_exam: dict[int, list[FolderWithDecks]] = {}
        for f in exam_folder_rows:
            folders_by_exam.setdefault(f["exam_id"], []).append(
                FolderWithDecks(id=f["id"], name=f["name"], decks=[])
            )

        stats_by_exam = {
            s["exam_id"]: (s["total_cards"], s["learned_cards"]) for s in stats_rows
        }

        exam_list: list[Exam] = []
        for e in exams:
            exam_id = e["id"]
            total_cards, learned_cards = stats_by_exam.get(exam_id, (0, 0))

            exam_date = self.time.parse_iso(e["date"]) or now
            delta = exam_date - now
            if delta.total_seconds() <= 0:
                countdown_str = "已結束"
                is_expired = True
            else:
                is_expired = False
                days = delta.days
                hours = int((delta.total_seconds() % 86400) // 3600)
                if days > 0:
                    countdown_str = f"剩餘 {days} 天 {hours} 小時"
                else:
                    minutes = int((delta.total_seconds() % 3600) // 60)
                    countdown_str = f"剩餘 {hours} 小時 {minutes} 分鐘"

            exam_list.append(
                Exam(
                    id=exam_id,
                    name=e["name"],
                    date=exam_date,
                    processed=bool(e["processed"]),
                    decks=decks_by_exam.get(exam_id, []),
                    folders=folders_by_exam.get(exam_id, []),
                    total_cards=total_cards,
                    learned_cards=learned_cards,
                    progress_percent=(
                        int((learned_cards / total_cards * 100))
                        if total_cards > 0
                        else 0
                    ),
                    days_remaining=delta.days,
                    seconds_remaining=int(delta.total_seconds()),
                    countdown_str=countdown_str,
                    is_expired=is_expired,
                )
            )

        return exam_list

    def get_exam_name(self, exam_id: int) -> str | None:
        rows = self.adapter.execute("SELECT name FROM exams WHERE id = ?", (exam_id,))
        return rows[0]["name"] if rows else None

    def create_exam(
        self,
        name: str,
        date_str: str,
        deck_ids: list[int] | None = None,
        folder_ids: list[int] | None = None,
    ) -> int:
        utc_dt = self.parse_user_datetime(date_str)
        if not utc_dt:
            raise ValueError("無效的考試日期與時間格式")

        now = self.time.now_utc()

        def _tx(conn):
            cur = conn.cursor()
            date_formatted = self.time.format_iso(utc_dt)

            cur.execute(
                "INSERT INTO exams (name, date) VALUES (?, ?)",
                (name.strip()[:500], date_formatted),
            )
            exam_id = cur.lastrowid

            try:
                if deck_ids:
                    cur.executemany(
                        "INSERT OR IGNORE INTO exam_decks (exam_id, deck_id) VALUES (?, ?)",
                        [(exam_id, did) for did in deck_ids],
                    )
                if folder_ids:
                    cur.executemany(
                        "INSERT OR IGNORE INTO exam_folders (exam_id, folder_id) VALUES (?, ?)",
                        [(exam_id, fid) for fid in folder_ids],
                    )
            except sqlite3.IntegrityError:
                raise ValueError("所選牌組或資料夾不存在或已被刪除！")

            self.distribute(exam_id, None, now, conn=conn)
            return exam_id

        return self.adapter.transaction(_tx)

    def parse_user_datetime(self, text: str) -> datetime | None:
        """Interpret user input without explicit timezone as UTC+8."""
        if not isinstance(text, str):
            return None
        stripped = text.strip()
        if not stripped:
            return None
        tz_utc8 = timezone(timedelta(hours=8))
        try:
            if len(stripped) == 10:
                local = datetime.strptime(stripped, "%Y-%m-%d").replace(tzinfo=tz_utc8)
                return local.astimezone(timezone.utc)
        except ValueError:
            return None
        if not re.search(r"([+-]\d{2}:?\d{2}|Z)$", stripped):
            parsed_naive = self.time.parse_iso(stripped)
            if parsed_naive is None:
                return None
            return parsed_naive.replace(tzinfo=tz_utc8).astimezone(timezone.utc)
        return self.time.parse_iso(stripped)

    def _parse_user_datetime(self, text: str) -> datetime | None:
        return self.parse_user_datetime(text)

    def delete_exam(self, exam_id: int) -> None:
        def _tx(conn):
            conn.execute("DELETE FROM exams WHERE id = ?", (exam_id,))

        self.adapter.transaction(_tx)

    def import_exams_csv_detailed(self, csv_text: str) -> tuple[int, list[str]]:
        if not csv_text or not csv_text.strip():
            return 0, []

        if len(csv_text) > self.CSV_MAX_SIZE:
            raise ValueError(f"CSV 內容過大（最大 {self.CSV_MAX_SIZE // 1024}KB）")

        stripped = csv_text.strip()
        try:
            parsed_rows = list(csv.reader(io.StringIO(stripped)))
        except csv.Error as e:
            raise ValueError(f"CSV 格式解析失敗：{str(e)}")
        if len(parsed_rows) > self.CSV_MAX_ROWS:
            raise ValueError(f"CSV 行數過多（最多 {self.CSV_MAX_ROWS} 行）")

        imported_exam_ids: set[int] = set()
        skipped_reasons: list[str] = []

        def _tx(conn):
            cur = conn.cursor()

            deck_map = {
                r["name"]: r["id"]
                for r in cur.execute("SELECT id, name FROM decks").fetchall()
            }
            folder_map = {
                r["name"]: r["id"]
                for r in cur.execute("SELECT id, name FROM folders").fetchall()
            }

            imported_count = 0
            now = self.time.now_utc()

            for row_num, row in enumerate(parsed_rows, 1):
                if not row or len(row) < 4:
                    skipped_reasons.append(f"第 {row_num} 行欄位不足")
                    continue

                name = row[0].strip()[:500]
                date_str = row[1].strip()
                scope_type = row[2].strip().lower()
                scope_name = row[3].strip()

                if not name or not date_str or not scope_name:
                    skipped_reasons.append(f"第 {row_num} 行包含空欄位")
                    continue

                deck_ids = []
                folder_ids = []

                if scope_type == "deck":
                    did = deck_map.get(scope_name)
                    if did is not None:
                        deck_ids.append(did)
                    else:
                        skipped_reasons.append(
                            f"第 {row_num} 行找不到牌組「{scope_name}」"
                        )
                        continue
                elif scope_type == "folder":
                    fid = folder_map.get(scope_name)
                    if fid is not None:
                        folder_ids.append(fid)
                    else:
                        skipped_reasons.append(
                            f"第 {row_num} 行找不到資料夾「{scope_name}」"
                        )
                        continue
                else:
                    skipped_reasons.append(
                        f"第 {row_num} 行範圍類型無效「{scope_type}」"
                    )
                    continue

                utc_dt = self.parse_user_datetime(date_str)
                if not utc_dt:
                    skipped_reasons.append(f"第 {row_num} 行日期格式無效「{date_str}」")
                    continue
                date_formatted = self.time.format_iso(utc_dt)

                existing = cur.execute(
                    "SELECT id FROM exams WHERE name = ? AND date = ?",
                    (name, date_formatted),
                ).fetchone()

                if existing:
                    exam_id = existing["id"]
                else:
                    cur.execute(
                        "INSERT INTO exams (name, date) VALUES (?, ?)",
                        (name, date_formatted),
                    )
                    exam_id = cur.lastrowid

                if deck_ids:
                    cur.executemany(
                        "INSERT OR IGNORE INTO exam_decks (exam_id, deck_id) VALUES (?, ?)",
                        [(exam_id, did) for did in deck_ids],
                    )
                if folder_ids:
                    cur.executemany(
                        "INSERT OR IGNORE INTO exam_folders (exam_id, folder_id) VALUES (?, ?)",
                        [(exam_id, fid) for fid in folder_ids],
                    )

                imported_exam_ids.add(exam_id)
                imported_count += 1

            if imported_count > 0:
                for eid in imported_exam_ids:
                    self.distribute(eid, None, now, conn=conn)

            return imported_count

        count = self.adapter.transaction(_tx)
        if skipped_reasons:
            logger.warning(
                "匯入考試 CSV 略過 %d 行：%s",
                len(skipped_reasons),
                "; ".join(skipped_reasons[:10]),
            )
        return count, skipped_reasons

    def import_exams_csv(self, csv_text: str) -> int:
        count, _ = self.import_exams_csv_detailed(csv_text)
        return count
