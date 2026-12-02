# schedulers/distribution.py
from __future__ import annotations

import random
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from adapters.sql_helpers import chunked
from domain.models import SchedulePlan
from domain.protocols import TimeProvider


def compute_exam_distribution_window(
    exam_date: datetime, now: datetime, time_provider: TimeProvider
) -> tuple[int, datetime]:
    """Compute remaining study-day slots and cutoff cap using UTC+8 day-cutoff dates."""
    now_cutoff_date = time_provider.day_cutoff_utc(now).date()
    exam_cutoff_date = time_provider.day_cutoff_utc(exam_date).date()
    total_days = (exam_cutoff_date - now_cutoff_date).days
    cutoff_date = exam_date - timedelta(days=7)
    cutoff_day_date = time_provider.day_cutoff_utc(cutoff_date).date()
    days_to_cutoff = (cutoff_day_date - now_cutoff_date).days
    days_for_new = days_to_cutoff if days_to_cutoff > 0 else max(1, total_days)
    cap_date = cutoff_date if days_to_cutoff > 0 else exam_date
    return days_for_new, cap_date


def schedule_card_batch(
    card_ids: Sequence[int],
    now: datetime,
    slots: int,
    cap_date: datetime,
    time_provider: TimeProvider,
    *,
    zero_jitter_on_day_zero: bool,
    random_start_when_under_slots: bool = False,
) -> tuple[list[tuple[str, int]], list[SchedulePlan]]:
    """Spread card_ids across `slots` days starting from `now`, capped before `cap_date`."""
    updates: list[tuple[str, int]] = []
    plans: list[SchedulePlan] = []
    if not card_ids:
        return updates, plans

    slots = max(1, slots)
    shuffled = list(card_ids)
    # Non-cryptographic card scheduling shuffle and jitter.
    random.shuffle(shuffled)  # nosec B311
    start_offset = (
        random.randrange(slots)  # nosec B311
        if random_start_when_under_slots and len(shuffled) < slots
        else 0
    )

    for i, card_id in enumerate(shuffled):
        day_offset = (i + start_offset) % slots
        jitter_minutes = (
            0
            if (zero_jitter_on_day_zero and day_offset == 0)
            else random.randint(0, 60)  # nosec B311
        )
        scheduled_dt = now + timedelta(days=day_offset, minutes=jitter_minutes)
        if scheduled_dt >= cap_date:
            scheduled_dt = max(now, cap_date - timedelta(minutes=1))
        updates.append((time_provider.format_iso(scheduled_dt), card_id))
        plans.append(SchedulePlan(card_id=card_id, next_review=scheduled_dt))
    return updates, plans


def sync_cards_for_active_exams(
    conn: Any,
    card_ids: Sequence[int],
    now: datetime,
    time_provider: TimeProvider,
) -> list[SchedulePlan]:
    """Sync unreviewed (reps=0) and late (reps>0, next_review > exam_date) cards for active future exams."""
    unique_ids = list(dict.fromkeys(card_ids))
    if not unique_ids:
        return []

    now_str = time_provider.format_iso(now)
    earliest_by_card: dict[int, tuple[int, datetime, int, str | None]] = {}

    for batch in chunked(unique_ids):
        placeholders = ",".join("?" for _ in batch)
        # Placeholders contains only "?" tokens.
        rows = conn.execute(
            f"""
            SELECT c.id AS card_id, c.reps AS reps, c.next_review AS next_review,
                   e.id AS exam_id, e.date AS exam_date
            FROM cards c
            JOIN card_decks cd ON cd.card_id = c.id
            JOIN (
                SELECT ed.deck_id, ex.id, ex.date
                FROM exam_decks ed
                JOIN exams ex ON ex.id = ed.exam_id
                WHERE ex.date > ? AND ex.processed = 0
                UNION ALL
                SELECT df.deck_id, ex.id, ex.date
                FROM exam_folders ef
                JOIN deck_folders df ON df.folder_id = ef.folder_id
                JOIN exams ex ON ex.id = ef.exam_id
                WHERE ex.date > ? AND ex.processed = 0
            ) e ON e.deck_id = cd.deck_id
            WHERE c.id IN ({placeholders})
            """,  # nosec B608
            (now_str, now_str, *batch),
        ).fetchall()

        for row in rows:
            exam_dt = time_provider.parse_iso(row["exam_date"])
            if exam_dt is None or exam_dt <= now:
                continue
            cid = row["card_id"]
            current = earliest_by_card.get(cid)
            if current is None or exam_dt < current[1]:
                earliest_by_card[cid] = (
                    row["exam_id"],
                    exam_dt,
                    row["reps"] or 0,
                    row["next_review"],
                )

    if not earliest_by_card:
        return []

    new_by_exam: dict[tuple[int, datetime], list[int]] = {}
    late_by_exam: dict[tuple[int, datetime], list[int]] = {}
    for cid, (exam_id, exam_dt, reps, next_review_str) in earliest_by_card.items():
        if reps == 0:
            new_by_exam.setdefault((exam_id, exam_dt), []).append(cid)
        elif next_review_str:
            nr_dt = time_provider.parse_iso(next_review_str)
            if nr_dt is not None and nr_dt > exam_dt:
                late_by_exam.setdefault((exam_id, exam_dt), []).append(cid)

    all_updates: list[tuple[str, int]] = []
    all_plans: list[SchedulePlan] = []
    all_exam_keys = set(new_by_exam.keys()) | set(late_by_exam.keys())
    for exam_key in all_exam_keys:
        _exam_id, exam_dt = exam_key
        slots, cap_date = compute_exam_distribution_window(exam_dt, now, time_provider)
        new_group = new_by_exam.get(exam_key, [])
        if new_group:
            updates, plans = schedule_card_batch(
                new_group,
                now,
                slots,
                cap_date,
                time_provider,
                zero_jitter_on_day_zero=True,
                random_start_when_under_slots=True,
            )
            all_updates.extend(updates)
            all_plans.extend(plans)
        late_group = late_by_exam.get(exam_key, [])
        if late_group:
            updates, plans = schedule_card_batch(
                late_group,
                now,
                slots,
                cap_date,
                time_provider,
                zero_jitter_on_day_zero=False,
                random_start_when_under_slots=True,
            )
            all_updates.extend(updates)
            all_plans.extend(plans)

    if all_updates:
        conn.executemany("UPDATE cards SET next_review = ? WHERE id = ?", all_updates)
    return all_plans


def distribute_new_cards_for_active_exams(
    conn: Any,
    card_ids: Sequence[int],
    now: datetime,
    time_provider: TimeProvider,
) -> list[SchedulePlan]:
    """Distribute unreviewed (reps=0) cards belonging to active future exams across remaining days."""
    return sync_cards_for_active_exams(conn, card_ids, now, time_provider)
