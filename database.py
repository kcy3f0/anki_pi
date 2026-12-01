# database.py - Strangler Fig facade: delegates to domain/repo/scheduler modules
from __future__ import annotations

import csv
import io
import logging
import math
import os
import sqlite3
from datetime import timedelta, timezone
from functools import lru_cache
from typing import TYPE_CHECKING, Iterator

from adapters.sqlite_adapter import SqliteAdapter
from config import Config
from domain.models import CardRow, CardScope, ExamScope
from domain.protocols import Notifier
from domain.time_provider import SystemTimeProvider
from notifiers.discord_notifier import DiscordNotifier
from notifiers.null_notifier import NullNotifier
from repos.card_repo import CardRepoImpl
from repos.folder_deck_repo import FolderDeckRepoImpl
from repos.settings_repo import SettingsRepoImpl
from schedulers.exam_scheduler import ExamSchedulerImpl
from schedulers.fsrc_scheduler import FsrcSchedulerImpl
from scripts.database_path import resolve_database_path

logger = logging.getLogger(__name__)

_db_path: str = Config.DATABASE_PATH
_explicit_db_path: bool = False
_explicit_webhook_url: str | None = None
_configured: bool = False

if TYPE_CHECKING:
    _adapter: SqliteAdapter
    _time_provider: SystemTimeProvider
    _card_repo: CardRepoImpl
    _folder_deck_repo: FolderDeckRepoImpl
    _settings_repo: SettingsRepoImpl
    _fsrc_scheduler: FsrcSchedulerImpl
    _exam_scheduler: ExamSchedulerImpl
    _notifier: Notifier

_LAZY_SINGLETONS = frozenset(
    {
        "_adapter",
        "_time_provider",
        "_card_repo",
        "_folder_deck_repo",
        "_settings_repo",
        "_fsrc_scheduler",
        "_exam_scheduler",
        "_notifier",
    }
)


def _close_current_adapter() -> None:
    adapter = globals().get("_adapter")
    if adapter is not None:
        adapter.close()


def configure_database(
    db_path: str | None = None, webhook_url: str | None = None
) -> None:
    """Initialize or reconfigure database adapter and domain service singletons."""
    global _db_path, _explicit_db_path, _explicit_webhook_url, _configured
    global _adapter, _time_provider, _card_repo
    global _folder_deck_repo, _settings_repo, _fsrc_scheduler
    global _exam_scheduler, _notifier

    _close_current_adapter()

    if db_path is not None:
        _db_path = db_path
        _explicit_db_path = True
    elif not _explicit_db_path:
        _db_path = str(resolve_database_path())

    if webhook_url is not None:
        _explicit_webhook_url = webhook_url

    if webhook_url is not None:
        resolved_webhook = webhook_url
    elif _explicit_webhook_url is not None:
        resolved_webhook = _explicit_webhook_url
    else:
        resolved_webhook = os.environ.get(
            "DISCORD_WEBHOOK_URL", Config.DISCORD_WEBHOOK_URL
        )

    _adapter = SqliteAdapter(_db_path)
    _time_provider = SystemTimeProvider()
    _card_repo = CardRepoImpl(_adapter, _time_provider)
    _folder_deck_repo = FolderDeckRepoImpl(_adapter, _time_provider)
    _settings_repo = SettingsRepoImpl(_adapter)
    _fsrc_scheduler = FsrcSchedulerImpl()
    _exam_scheduler = ExamSchedulerImpl(
        _adapter, _card_repo, _folder_deck_repo, _settings_repo, _time_provider
    )
    if resolved_webhook:
        _notifier = DiscordNotifier(resolved_webhook)
    else:
        _notifier = NullNotifier()
    _configured = True


def _ensure_configured() -> None:
    if not _configured:
        configure_database()


def __getattr__(name: str):
    if name in _LAZY_SINGLETONS:
        _ensure_configured()
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def reset_db_adapter(db_path: str | None = None) -> None:
    """Alias for configure_database() to support single-process test isolation."""
    configure_database(db_path=db_path)


# Backward compatibility: expose get_db_connection for legacy tests
def get_db_connection():
    _ensure_configured()
    conn = sqlite3.connect(_db_path, timeout=30.0)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.row_factory = sqlite3.Row
    return conn


# Re-export time utilities for backward compatibility
_tp = SystemTimeProvider()
parse_db_datetime = _tp.parse_iso
format_datetime_for_db = _tp.format_iso
get_day_cutoff_utc = _tp.day_cutoff_utc


class StudyCardsResult(tuple):
    """Backwards-compatible result tuple for study cards.
    Unpacks as `new_cards, due_cards = res`, and provides `.next_due_at` attribute.
    """

    new_cards: list
    due_cards: list
    next_due_at: str | None

    def __new__(cls, new_cards, due_cards, next_due_at=None):
        instance = super().__new__(cls, (new_cards, due_cards))
        instance.new_cards = new_cards
        instance.due_cards = due_cards
        instance.next_due_at = next_due_at
        return instance


def _card_to_dict(c: CardRow) -> dict:
    return {
        "id": c.id,
        "front": c.front,
        "back": c.back,
        "card_type": c.card_type,
        "next_review": c.next_review,
        "state": c.state,
        "step": c.step,
        "stability": c.stability,
        "difficulty": c.difficulty,
        "last_review": c.last_review,
        "reps": c.reps,
        "lapses": c.lapses,
        "deck_names": c.deck_names,
        "deck_ids": c.deck_ids,
    }


def _get_daily_new_limit() -> int:
    _ensure_configured()
    try:
        return max(0, int(_settings_repo.get("daily_new_limit", "0") or "0"))
    except (TypeError, ValueError):
        return 0


def get_all_folders():
    _ensure_configured()
    return [{"id": f.id, "name": f.name} for f in _folder_deck_repo.list_all_folders()]


def get_all_decks():
    _ensure_configured()
    return [{"id": d.id, "name": d.name} for d in _folder_deck_repo.list_all_decks()]


def get_deck_by_id(deck_id: int):
    _ensure_configured()
    deck = _folder_deck_repo.get_deck_by_id(deck_id)
    if not deck:
        return None
    return {"id": deck.id, "name": deck.name}


def get_folder_by_id(folder_id: int):
    _ensure_configured()
    name = _folder_deck_repo.get_folder_name(folder_id)
    if name is None:
        return None
    return {"id": folder_id, "name": name}


def get_exam_by_id(exam_id: int):
    _ensure_configured()
    name = _exam_scheduler.get_exam_name(exam_id)
    if name is None:
        return None
    return {"id": exam_id, "name": name}


def get_folders_with_decks():
    _ensure_configured()
    folders, unassigned = _folder_deck_repo.list_folders_with_decks()
    folder_list = []
    for f in folders:
        decks_in_folder = [
            {
                "id": d.id,
                "name": d.name,
                "new_count": d.new_count,
                "due_count": d.due_count,
            }
            for d in f.decks
        ]
        folder_list.append({"id": f.id, "name": f.name, "decks": decks_in_folder})
    unassigned_list = [
        {
            "id": d.id,
            "name": d.name,
            "new_count": d.new_count,
            "due_count": d.due_count,
        }
        for d in unassigned
    ]
    return folder_list, unassigned_list


def create_folder(name):
    _ensure_configured()
    return _folder_deck_repo.create_folder(name)


def delete_folder(folder_id):
    _ensure_configured()
    _folder_deck_repo.delete_folder(folder_id)


def create_deck(name, folder_ids=None):
    _ensure_configured()
    return _folder_deck_repo.create_deck(name, folder_ids or [])


def update_deck(deck_id, name, folder_ids=None, card_type=None):
    _ensure_configured()
    _folder_deck_repo.update_deck(deck_id, name, folder_ids or [], card_type)


def delete_deck(deck_id):
    _ensure_configured()
    _folder_deck_repo.delete_deck(deck_id)


def get_deck_folders(deck_id):
    _ensure_configured()
    return _folder_deck_repo.get_deck_folders(deck_id)


# --- Card Management ---


def get_all_cards_paged(search="", page=1, limit=50, deck_id=None):
    _ensure_configured()
    scope = CardScope(deck_id=deck_id) if deck_id else CardScope()
    cards, total = _card_repo.list(scope, search, page, limit)
    return [_card_to_dict(c) for c in cards], total


def get_card_by_id(card_id):
    _ensure_configured()
    card = _card_repo.get_by_id(card_id)
    return _card_to_dict(card) if card else None


def add_card(front, back, card_type, deck_ids):
    _ensure_configured()
    card_id, merged = _card_repo.add(front, back, card_type, deck_ids)
    if merged:
        from domain.events import CardsImportedEvent

        _notifier.notify(CardsImportedEvent(imported=0, merged=1))
    return card_id, merged


def update_card(card_id, front, back, card_type, deck_ids):
    _ensure_configured()
    _card_repo.update(card_id, front, back, card_type, deck_ids)


def delete_card(card_id):
    _ensure_configured()
    _card_repo.delete(card_id)


def import_csv_data(csv_text, deck_ids, card_type="recognize"):
    _ensure_configured()
    imported, merged = _card_repo.import_csv(csv_text, deck_ids, card_type)
    if imported or merged:
        from domain.events import CardsImportedEvent

        _notifier.notify(CardsImportedEvent(imported=imported, merged=merged))
    return imported, merged


# --- Spaced Repetition (FSRS) Study ---


def get_study_cards(deck_id=None, folder_id=None, exam_id=None):
    _ensure_configured()
    scope = ExamScope()
    if deck_id:
        scope["deck_id"] = deck_id
    elif folder_id:
        scope["folder_id"] = folder_id
    elif exam_id:
        scope["exam_id"] = exam_id

    due_cards = _exam_scheduler.get_due_cards(
        scope, _time_provider.now_utc(), _get_daily_new_limit()
    )
    return StudyCardsResult(
        [_card_to_dict(c) for c in due_cards.new_cards],
        [_card_to_dict(c) for c in due_cards.due_cards],
        due_cards.next_due_at,
    )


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


def submit_card_review(card_id, rating_val, request_id=None, duration=0):
    _ensure_configured()
    now = _time_provider.now_utc()

    def _tx(conn):
        if request_id:
            prior = _card_repo.get_review_request(request_id, conn=conn)
            if prior:
                prior_card_id, prior_next_review = prior
                if prior_card_id != card_id:
                    raise ValueError("request_id 已被其他卡片使用。")
                return ("cached", prior_next_review, None)

        card_state = _card_repo.get_card_state(card_id, conn=conn)
        if not card_state:
            logger.warning("嘗試複習不存在的卡片: card_id=%d", card_id)
            return ("missing", None, None)

        settings_map = _settings_repo.get_many(
            ("desired_retention", "fsrs_weights", "daily_new_limit"), conn=conn
        )
        try:
            daily_new_limit = max(
                0, int(settings_map.get("daily_new_limit", "0") or "0")
            )
        except (TypeError, ValueError):
            daily_new_limit = 0

        if not card_state.reps and daily_new_limit > 0:
            _card_repo.check_daily_new_limit(conn, now, daily_new_limit)

        retention = _parse_retention(settings_map.get("desired_retention"))
        parameters = _parse_fsrs_parameters(settings_map.get("fsrs_weights"))
        exam_cutoff = _exam_scheduler.get_earliest_exam_cutoff(
            card_id, now=now, conn=conn
        )

        scheduled = _fsrc_scheduler.review(
            card_state,
            rating_val,
            now,
            retention,
            exam_cutoff,
            parameters=parameters,
        )

        reps = card_state.reps + 1
        lapses = card_state.lapses + (1 if rating_val == 1 else 0)

        saved = _card_repo.save_review_with_log(
            card_id,
            scheduled,
            reps,
            lapses,
            now,
            rating_val,
            card_state.state,
            duration=duration,
            request_id=request_id,
            conn=conn,
            daily_new_limit=daily_new_limit,
        )
        card_row = _card_repo.get_by_id(card_id, conn=conn)
        if not saved:
            return ("cached", card_row.next_review if card_row else None, None)
        return ("saved", card_row, scheduled)

    status, payload, scheduled = _adapter.transaction(_tx)
    if status == "missing":
        return None
    if status == "cached":
        return payload

    card_row = payload
    deck_names = card_row.deck_names if card_row else []

    from domain.events import CardReviewedEvent

    _notifier.notify(
        CardReviewedEvent(
            card_id=card_id,
            front=card_row.front if card_row else "",
            rating=rating_val,
            deck_names=deck_names,
            next_review=scheduled.next_review,
        )
    )

    return _time_provider.format_iso(scheduled.next_review)


# --- System/Settings Operations ---


def reset_all_learning_progress():
    _ensure_configured()
    _card_repo.reset_all_progress()
    from domain.events import ProgressResetEvent

    _notifier.notify(ProgressResetEvent())


def delete_all_app_data():
    _ensure_configured()
    _settings_repo.clear_all_data()
    from domain.events import DataClearedEvent

    _notifier.notify(DataClearedEvent())


def get_setting(key, default=None):
    _ensure_configured()
    return _settings_repo.get(key, default)


def set_setting(key, value):
    _ensure_configured()
    _settings_repo.set(key, value)


# --- Exam Schedule & Vocabulary Adjustments ---


def parse_input_datetime(date_str):
    _ensure_configured()
    return _time_provider.parse_iso(date_str)


def distribute_exam_cards(exam_id, conn=None):
    _ensure_configured()
    return _exam_scheduler.distribute(
        exam_id, None, _time_provider.now_utc(), conn=conn
    )


def process_expired_exams():
    _ensure_configured()
    _exam_scheduler.process_expired(_time_provider.now_utc())


def get_all_exams(active_only: bool = False):
    _ensure_configured()
    exams = _exam_scheduler.get_all_exams(active_only=active_only)
    exam_list = []
    for e in exams:
        exam_list.append(
            {
                "id": e.id,
                "name": e.name,
                "date": _time_provider.format_iso(e.date),
                "display_date": e.date.astimezone(
                    timezone(timedelta(hours=8))
                ).strftime("%Y-%m-%d"),
                "processed": e.processed,
                "decks": [{"id": d.id, "name": d.name} for d in e.decks],
                "folders": [{"id": f.id, "name": f.name} for f in e.folders],
                "total_cards": e.total_cards,
                "learned_cards": e.learned_cards,
                "progress_percent": e.progress_percent,
                "days_remaining": e.days_remaining,
                "seconds_remaining": e.seconds_remaining,
                "countdown_str": e.countdown_str,
                "is_expired": e.is_expired,
            }
        )
    return exam_list


def create_exam(name, date_str, deck_ids=None, folder_ids=None):
    _ensure_configured()
    exam_id = _exam_scheduler.create_exam(
        name, date_str, deck_ids or [], folder_ids or []
    )
    utc_dt = _exam_scheduler.parse_user_datetime(date_str)
    from domain.events import ExamCreatedEvent

    if utc_dt is not None:
        _notifier.notify(ExamCreatedEvent(name=name, date=utc_dt))
    return exam_id


def delete_exam(exam_id):
    _ensure_configured()
    exam_name = _exam_scheduler.get_exam_name(exam_id)
    _exam_scheduler.delete_exam(exam_id)
    if exam_name:
        from domain.events import ExamDeletedEvent

        _notifier.notify(ExamDeletedEvent(name=exam_name))


def import_exams_csv(csv_text):
    _ensure_configured()
    count = _exam_scheduler.import_exams_csv(csv_text)
    if count:
        from domain.events import ExamsImportedEvent

        _notifier.notify(ExamsImportedEvent(count=count))
    return count


def import_exams_csv_detailed(csv_text: str) -> tuple[int, list[str]]:
    _ensure_configured()
    count, skipped = _exam_scheduler.import_exams_csv_detailed(csv_text)
    if count:
        from domain.events import ExamsImportedEvent

        _notifier.notify(ExamsImportedEvent(count=count))
    return count, skipped


def validate_fsrs_weights(weights):
    """Validate weights against the installed FSRS implementation."""
    _ensure_configured()
    _fsrc_scheduler.validate_parameters(tuple(weights))


def get_today_cards(only_exams=True):
    _ensure_configured()
    due = _exam_scheduler.get_today_cards(
        only_exams, _time_provider.now_utc(), _get_daily_new_limit()
    )
    return StudyCardsResult(
        [_card_to_dict(c) for c in due.new_cards],
        [_card_to_dict(c) for c in due.due_cards],
        due.next_due_at,
    )


def get_today_summary_stats():
    _ensure_configured()
    return _exam_scheduler.get_today_summary_stats(
        _time_provider.now_utc(), _get_daily_new_limit()
    )


def stream_revlog_csv(batch_size: int = 1000) -> Iterator[str]:
    """Yield revlog CSV lines in batches to keep memory bounded."""
    _ensure_configured()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["card_id", "review_time", "review_rating", "review_state", "review_duration"]
    )
    yield buf.getvalue()

    last_id = 0
    while True:
        rows = _card_repo.list_revlog_batch(last_id, batch_size)
        if not rows:
            break

        buf = io.StringIO()
        writer = csv.writer(buf)
        for r in rows:
            last_id = r["id"]
            dt = _time_provider.parse_iso(r["review_time"])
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


def get_revlog_csv_string():
    return "".join(stream_revlog_csv())


def init_db_schema():
    # Already handled by SqliteAdapter auto_init
    _ensure_configured()
