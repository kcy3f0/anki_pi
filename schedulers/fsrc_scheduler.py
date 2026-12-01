# schedulers/fsrc_scheduler.py
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from fsrs import Card, Rating, Scheduler, State

from domain.models import CardState, ScheduledReview


@lru_cache(maxsize=32)
def _get_cached_scheduler(
    desired_retention: float, parameters: tuple[float, ...] | None
) -> Scheduler:
    if parameters is not None:
        return Scheduler(parameters=parameters, desired_retention=desired_retention)
    return Scheduler(desired_retention=desired_retention)


class FsrcSchedulerImpl:
    """Stateless FSRS scheduler wrapper."""

    def validate_parameters(self, weights: tuple[float, ...]) -> None:
        if len(weights) != 21:
            raise ValueError("FSRS parameters must be 21 floats")
        if not all(
            isinstance(w, (int, float)) and not isinstance(w, bool) and math.isfinite(w)
            for w in weights
        ):
            raise ValueError("FSRS parameters must all be finite numbers")
        # Let the installed FSRS version enforce its parameter bounds now,
        # before a bad setting can make every review request fail.
        _get_cached_scheduler(0.9, weights)

    @staticmethod
    def _resolve_initial_state(card: CardState) -> State:
        if card.reps <= 0:
            return State.Learning
        has_memory_stats = card.stability is not None and card.difficulty is not None
        if card.state in (1, 2, 3) and (card.state == 1 or has_memory_stats):
            return State(card.state)
        if has_memory_stats:
            return State.Review
        return State.Learning

    def review(
        self,
        card: CardState,
        rating: int,
        now: datetime,
        retention: float,
        exam_cutoff: datetime | None = None,
        parameters: tuple[float, ...] | None = None,
    ) -> ScheduledReview:
        if rating not in (1, 2, 3, 4):
            raise ValueError("rating must be 1..4")
        if not (
            isinstance(retention, (int, float))
            and not isinstance(retention, bool)
            and math.isfinite(retention)
            and 0.0 < retention < 1.0
        ):
            raise ValueError("desired_retention must be between 0 and 1")

        fsrs_card = Card()
        fsrs_card.state = self._resolve_initial_state(card)
        fsrs_card.step = card.step
        fsrs_card.stability = card.stability
        fsrs_card.difficulty = card.difficulty
        fsrs_card.last_review = card.last_review
        fsrs_card.due = card.due if card.due is not None else now

        s = _get_cached_scheduler(float(retention), parameters)
        new_card, _review_log = s.review_card(fsrs_card, Rating(rating), now)

        adjusted_due = new_card.due
        if adjusted_due.tzinfo is None:
            adjusted_due = adjusted_due.replace(tzinfo=timezone.utc)
        else:
            adjusted_due = adjusted_due.astimezone(timezone.utc)

        if exam_cutoff and now < exam_cutoff <= adjusted_due:
            capped_due = exam_cutoff - timedelta(days=1)
            if capped_due <= now:
                # Keep a future opportunity during the final day, even when
                # less than an hour remains. Never return a time in the past.
                capped_due = now + (exam_cutoff - now) / 2
            adjusted_due = capped_due

        if new_card.stability is None or new_card.difficulty is None:
            raise RuntimeError("FSRS review_card did not populate stability/difficulty")

        return ScheduledReview(
            next_review=adjusted_due,
            state=new_card.state.value,
            step=0 if new_card.step is None else new_card.step,
            stability=new_card.stability,
            difficulty=new_card.difficulty,
            last_review=new_card.last_review
            if new_card.last_review is not None
            else now,
        )
