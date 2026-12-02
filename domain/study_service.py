# domain/study_service.py
from __future__ import annotations

import csv
import io
import logging
import math
from dataclasses import dataclass
from functools import lru_cache
from typing import Iterator

from adapters.sqlite_adapter import SqliteAdapter
from domain.events import CardReviewedEvent
from domain.protocols import Notifier
from domain.time_provider import SystemTimeProvider
from notifiers.discord_notifier import DiscordNotifier
from notifiers.null_notifier import NullNotifier
from repos.card_repo import CardRepoImpl
from repos.folder_deck_repo import FolderDeckRepoImpl
from repos.settings_repo import SettingsRepoImpl
from schedulers.exam_scheduler import ExamSchedulerImpl
from schedulers.fsrc_scheduler import FsrcSchedulerImpl

logger = logging.getLogger(__name__)


def _parse_retention(raw: str | None) -> float:
    candidate = raw or "0.9"
    try:
        val = float(candidate)
        if math.isfinite(val) and 0.0 < val < 1.0:
            return val
    except (TypeError, ValueError):
        pass
    logger.warning("設定中的 desired_retention 無效 (%r)，改用預設 0.9", raw)
    return 0.9


@lru_cache(maxsize=16)
def _parse_validated_weights(weights_str: str) -> tuple[float, ...]:
    weights = tuple(float(w.strip()) for w in weights_str.split(","))
    FsrcSchedulerImpl().validate_parameters(weights)
    return weights


def _parse_fsrs_parameters(raw: str | None) -> tuple[float, ...] | None:
    weights_str = (raw or "").strip()
    if not weights_str or weights_str == "預設 (尚未最佳化)":
        return None
    try:
        return _parse_validated_weights(weights_str)
    except ValueError as e:
        logger.error("FSRS 參數解析或驗證失敗，改用預設參數: %s", e)
        return None


class StudyService:
    """Coordinates card review submission and revlog CSV streaming."""

    def __init__(
        self,
        adapter: SqliteAdapter,
        card_repo: CardRepoImpl,
        settings_repo: SettingsRepoImpl,
        exam_scheduler: ExamSchedulerImpl,
        fsrc_scheduler: FsrcSchedulerImpl,
        time_provider: SystemTimeProvider,
        notifier: Notifier,
    ) -> None:
        self.adapter = adapter
        self.card_repo = card_repo
        self.settings_repo = settings_repo
        self.exam_scheduler = exam_scheduler
        self.fsrc_scheduler = fsrc_scheduler
        self.time = time_provider
        self.notifier = notifier

    def submit_card_review(
        self,
        card_id: int,
        rating_val: int,
        request_id: str | None = None,
        duration: int = 0,
    ) -> str | None:
        now = self.time.now_utc()

        def _tx(conn):
            if request_id:
                prior = self.card_repo.get_review_request(request_id, conn=conn)
                if prior:
                    prior_card_id, prior_next_review = prior
                    if prior_card_id != card_id:
                        raise ValueError("request_id 已被其他卡片使用。")
                    return ("cached", prior_next_review, None)

            card_state = self.card_repo.get_card_state(card_id, conn=conn)
            if not card_state:
                logger.warning("嘗試複習不存在的卡片: card_id=%d", card_id)
                return ("missing", None, None)

            settings_map = self.settings_repo.get_many(
                ("desired_retention", "fsrs_weights", "daily_new_limit"), conn=conn
            )
            try:
                daily_new_limit = max(
                    0, int(settings_map.get("daily_new_limit", "0") or "0")
                )
            except (TypeError, ValueError):
                daily_new_limit = 0

            if not card_state.reps and daily_new_limit > 0:
                self.card_repo.check_daily_new_limit(conn, now, daily_new_limit)

            retention = _parse_retention(settings_map.get("desired_retention"))
            parameters = _parse_fsrs_parameters(settings_map.get("fsrs_weights"))
            exam_cutoff = self.exam_scheduler.get_earliest_exam_cutoff(
                card_id, now=now, conn=conn
            )

            scheduled = self.fsrc_scheduler.review(
                card_state,
                rating_val,
                now,
                retention,
                exam_cutoff,
                parameters=parameters,
            )

            reps = card_state.reps + 1
            lapses = card_state.lapses + (1 if rating_val == 1 else 0)
            # Legacy unreviewed cards with state=1, reps=0 must log review_state=0 for daily quota.
            previous_state = 0 if card_state.reps == 0 else card_state.state

            saved = self.card_repo.save_review_with_log(
                card_id,
                scheduled,
                reps,
                lapses,
                now,
                rating_val,
                previous_state,
                duration=duration,
                request_id=request_id,
                conn=conn,
                daily_new_limit=daily_new_limit,
                skip_limit_check=True,
            )
            card_row = self.card_repo.get_by_id(card_id, conn=conn)
            if not saved:
                return ("cached", card_row.next_review if card_row else None, None)
            return ("saved", card_row, scheduled)

        status, payload, scheduled = self.adapter.transaction(_tx)
        if status == "missing":
            return None
        if status == "cached":
            return payload

        card_row = payload
        deck_names = card_row.deck_names if card_row else []
        self.notifier.notify(
            CardReviewedEvent(
                card_id=card_id,
                front=card_row.front if card_row else "",
                rating=rating_val,
                deck_names=deck_names,
                next_review=scheduled.next_review,
            )
        )

        return self.time.format_iso(scheduled.next_review)

    def stream_revlog_csv(self, batch_size: int = 1000) -> Iterator[str]:
        """Yield revlog CSV lines in batches to keep memory bounded."""
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "card_id",
                "review_time",
                "review_rating",
                "review_state",
                "review_duration",
            ]
        )
        yield buf.getvalue()

        last_id = 0
        while True:
            rows = self.card_repo.list_revlog_batch(last_id, batch_size)
            if not rows:
                break

            buf = io.StringIO()
            writer = csv.writer(buf)
            for r in rows:
                last_id = r["id"]
                dt = self.time.parse_iso(r["review_time"])
                if dt is None:
                    logger.warning(
                        "revlog id=%s 的 review_time 無效 (%r)，以空值匯出",
                        r["id"],
                        r["review_time"],
                    )
                    ts_ms: int | str = ""
                else:
                    ts_ms = int(dt.timestamp() * 1000)
                writer.writerow(
                    [
                        r["card_id"],
                        ts_ms,
                        r["review_rating"],
                        r["review_state"],
                        r["review_duration"],
                    ]
                )
            yield buf.getvalue()

    def get_revlog_csv_string(self) -> str:
        return "".join(self.stream_revlog_csv())


@dataclass
class AppContainer:
    """Dependency injection container for application services and repositories."""

    adapter: SqliteAdapter
    time_provider: SystemTimeProvider
    card_repo: CardRepoImpl
    folder_deck_repo: FolderDeckRepoImpl
    settings_repo: SettingsRepoImpl
    fsrc_scheduler: FsrcSchedulerImpl
    exam_scheduler: ExamSchedulerImpl
    notifier: Notifier
    study_service: StudyService


def create_app_container(db_path: str, webhook_url: str = "") -> AppContainer:
    """Build a wired AppContainer for the given SQLite path and optional Discord webhook."""
    adapter = SqliteAdapter(db_path)
    time_provider = SystemTimeProvider()
    card_repo = CardRepoImpl(adapter, time_provider)
    folder_deck_repo = FolderDeckRepoImpl(adapter, time_provider)
    settings_repo = SettingsRepoImpl(adapter)
    fsrc_scheduler = FsrcSchedulerImpl()
    exam_scheduler = ExamSchedulerImpl(
        adapter, card_repo, folder_deck_repo, settings_repo, time_provider
    )
    notifier: Notifier = DiscordNotifier(webhook_url) if webhook_url else NullNotifier()
    study_service = StudyService(
        adapter=adapter,
        card_repo=card_repo,
        settings_repo=settings_repo,
        exam_scheduler=exam_scheduler,
        fsrc_scheduler=fsrc_scheduler,
        time_provider=time_provider,
        notifier=notifier,
    )
    return AppContainer(
        adapter=adapter,
        time_provider=time_provider,
        card_repo=card_repo,
        folder_deck_repo=folder_deck_repo,
        settings_repo=settings_repo,
        fsrc_scheduler=fsrc_scheduler,
        exam_scheduler=exam_scheduler,
        notifier=notifier,
        study_service=study_service,
    )
