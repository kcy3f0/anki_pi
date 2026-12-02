# database.py - Strangler Fig facade: delegates to domain/repo/scheduler modules
from __future__ import annotations

from datetime import timedelta, timezone
import logging
import os
import sqlite3
from typing import TYPE_CHECKING, Iterator

from adapters.sqlite_adapter import SqliteAdapter
from config import Config
from domain.models import CardRow, CardScope, ExamScope
from domain.protocols import Notifier
from domain.study_service import AppContainer, StudyService, create_app_container
from domain.time_provider import SystemTimeProvider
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
    _container: AppContainer
    _adapter: SqliteAdapter
    _time_provider: SystemTimeProvider
    _card_repo: CardRepoImpl
    _folder_deck_repo: FolderDeckRepoImpl
    _settings_repo: SettingsRepoImpl
    _fsrc_scheduler: FsrcSchedulerImpl
    _exam_scheduler: ExamSchedulerImpl
    _notifier: Notifier
    _study_service: StudyService

_LAZY_SINGLETONS = frozenset(
    {
        "_container",
        "_adapter",
        "_time_provider",
        "_card_repo",
        "_folder_deck_repo",
        "_settings_repo",
        "_fsrc_scheduler",
        "_exam_scheduler",
        "_notifier",
        "_study_service",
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
    global _container, _adapter, _time_provider, _card_repo
    global _folder_deck_repo, _settings_repo, _fsrc_scheduler
    global _exam_scheduler, _notifier, _study_service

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

    _container = create_app_container(_db_path, resolved_webhook or "")
    _adapter = _container.adapter
    _time_provider = _container.time_provider
    _card_repo = _container.card_repo
    _folder_deck_repo = _container.folder_deck_repo
    _settings_repo = _container.settings_repo
    _fsrc_scheduler = _container.fsrc_scheduler
    _exam_scheduler = _container.exam_scheduler
    _notifier = _container.notifier
    _study_service = _container.study_service
    _configured = True


def get_container() -> AppContainer:
    _ensure_configured()
    return _container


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


def submit_card_review(card_id, rating_val, request_id=None, duration=0):
    _ensure_configured()
    return _study_service.submit_card_review(
        card_id, rating_val, request_id=request_id, duration=duration
    )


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
    return _study_service.stream_revlog_csv(batch_size=batch_size)


def get_revlog_csv_string():
    _ensure_configured()
    return _study_service.get_revlog_csv_string()


def init_db_schema():
    # Already handled by SqliteAdapter auto_init
    _ensure_configured()
