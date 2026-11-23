# schedulers/fsrc_scheduler.py
from __future__ import annotations
import math
from datetime import datetime, timezone, timedelta
from fsrs import Scheduler, Card, Rating, State
from domain.models import CardState, ScheduledReview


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
        Scheduler(parameters=weights)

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
        fsrs_card.state = State(card.state) if card.reps > 0 else State.Learning
        fsrs_card.step = card.step
        fsrs_card.stability = card.stability
        fsrs_card.difficulty = card.difficulty
        fsrs_card.last_review = card.last_review
        fsrs_card.due = card.due

        s = (
            Scheduler(parameters=parameters, desired_retention=retention)
            if parameters is not None
            else Scheduler(desired_retention=retention)
        )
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

        return ScheduledReview(
            next_review=adjusted_due,
            state=new_card.state.value,
            step=new_card.step,
            stability=new_card.stability,
            difficulty=new_card.difficulty,
            last_review=new_card.last_review,
        )
