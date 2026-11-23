# database.py - Strangler Fig facade: delegates to domain/repo/scheduler modules
from __future__ import annotations
import csv
import io
import logging
import math
import sqlite3
from datetime import timedelta, timezone
from typing import Iterator
from config import Config
from adapters.sqlite_adapter import SqliteAdapter
from domain.time_provider import SystemTimeProvider
from repos.card_repo import CardRepoImpl
from repos.folder_deck_repo import FolderDeckRepoImpl
from repos.settings_repo import SettingsRepoImpl
from schedulers.fsrc_scheduler import FsrcSchedulerImpl
from schedulers.exam_scheduler import ExamSchedulerImpl
from domain.protocols import Notifier
from notifiers.discord_notifier import DiscordNotifier
from notifiers.null_notifier import NullNotifier
from domain.models import CardRow, CardScope, ExamScope

logger = logging.getLogger(__name__)

_db_path: str = Config.DATABASE_PATH
_adapter: SqliteAdapter
_time_provider: SystemTimeProvider
_card_repo: CardRepoImpl
_folder_deck_repo: FolderDeckRepoImpl
_settings_repo: SettingsRepoImpl
_fsrc_scheduler: FsrcSchedulerImpl
_exam_scheduler: ExamSchedulerImpl
_notifier: Notifier


def configure_database(
    db_path: str | None = None, webhook_url: str | None = None
) -> None:
    """Initialize or reconfigure database adapter and domain service singletons."""
    global _db_path, _adapter, _time_provider, _card_repo
    global _folder_deck_repo, _settings_repo, _fsrc_scheduler
    global _exam_scheduler, _notifier

    if db_path is not None:
        _db_path = db_path
    resolved_webhook = (
        Config.DISCORD_WEBHOOK_URL if webhook_url is None else webhook_url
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


def reset_db_adapter(db_path: str | None = None) -> None:
    """Alias for configure_database() to support single-process test isolation."""
    configure_database(db_path=db_path)


configure_database()


# Backward compatibility: expose get_db_connection for legacy tests
def get_db_connection():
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
    try:
        return max(0, int(_settings_repo.get("daily_new_limit", "0") or "0"))
    except (TypeError, ValueError):
        return 0


def get_all_folders():
    return [{"id": f.id, "name": f.name} for f in _folder_deck_repo.list_all_folders()]


def get_all_decks():
    return [{"id": d.id, "name": d.name} for d in _folder_deck_repo.list_all_decks()]


def get_deck_by_id(deck_id: int):
    deck = _folder_deck_repo.get_deck_by_id(deck_id)
    if not deck:
        return None
    return {"id": deck.id, "name": deck.name}


def get_folder_by_id(folder_id: int):
    name = _folder_deck_repo.get_folder_name(folder_id)
    if name is None:
        return None
    return {"id": folder_id, "name": name}


def get_exam_by_id(exam_id: int):
    name = _exam_scheduler.get_exam_name(exam_id)
    if name is None:
        return None
    return {"id": exam_id, "name": name}


def get_folders_with_decks():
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
    return _folder_deck_repo.create_folder(name)


def delete_folder(folder_id):
    _folder_deck_repo.delete_folder(folder_id)


def create_deck(name, folder_ids=None):
    return _folder_deck_repo.create_deck(name, folder_ids or [])


def update_deck(deck_id, name, folder_ids=None, card_type=None):
    _folder_deck_repo.update_deck(deck_id, name, folder_ids or [], card_type)


def delete_deck(deck_id):
    _folder_deck_repo.delete_deck(deck_id)


def get_deck_folders(deck_id):
    return _folder_deck_repo.get_deck_folders(deck_id)


# --- Card Management ---


def get_all_cards_paged(search="", page=1, limit=50, deck_id=None):
    scope = CardScope(deck_id=deck_id) if deck_id else CardScope()
    cards, total = _card_repo.list(scope, search, page, limit)
    return [_card_to_dict(c) for c in cards], total


def get_card_by_id(card_id):
    card = _card_repo.get_by_id(card_id)
    return _card_to_dict(card) if card else None


def add_card(front, back, card_type, deck_ids):
    card_id, merged = _card_repo.add(front, back, card_type, deck_ids)
    if merged:
        from domain.events import CardsImportedEvent

        _notifier.notify(CardsImportedEvent(imported=0, merged=1))
    return card_id, merged


def update_card(card_id, front, back, card_type, deck_ids):
    _card_repo.update(card_id, front, back, card_type, deck_ids)


def delete_card(card_id):
    _card_repo.delete(card_id)


def import_csv_data(csv_text, deck_ids, card_type="recognize"):
    imported, merged = _card_repo.import_csv(csv_text, deck_ids, card_type)
    if imported or merged:
        from domain.events import CardsImportedEvent

        _notifier.notify(CardsImportedEvent(imported=imported, merged=merged))
    return imported, merged


# --- Spaced Repetition (FSRS) Study ---


def get_study_cards(deck_id=None, folder_id=None, exam_id=None):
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


def _load_retention_setting() -> float:
    raw = _settings_repo.get("desired_retention", "0.9") or "0.9"
    try:
        val = float(raw)
        if math.isfinite(val) and 0.0 < val < 1.0:
            return val
    except (TypeError, ValueError):
        pass
    logger.warning("設定中的 desired_retention 無效 (%r)，改用預設 0.9", raw)
    return 0.9


def _load_fsrs_parameters_setting() -> tuple[float, ...] | None:
    weights_str = (_settings_repo.get("fsrs_weights", "") or "").strip()
    if not weights_str:
        return None
    try:
        weights = tuple(float(w.strip()) for w in weights_str.split(","))
        _fsrc_scheduler.validate_parameters(weights)
        return weights
    except ValueError as e:
        logger.error("FSRS 參數解析或驗證失敗，改用預設參數: %s", e)
        return None


def submit_card_review(card_id, rating_val, request_id=None):
    if request_id:
        prior = _card_repo.get_review_request(request_id)
        if prior:
            prior_card_id, prior_next_review = prior
            if prior_card_id != card_id:
                raise ValueError("request_id 已被其他卡片使用。")
            return prior_next_review

    card_state = _card_repo.get_card_state(card_id)
    if not card_state:
        logger.warning("嘗試複習不存在的卡片: card_id=%d", card_id)
        return None

    retention = _load_retention_setting()
    parameters = _load_fsrs_parameters_setting()

    exam_cutoff = _exam_scheduler.get_earliest_exam_cutoff(card_id)
    now = _time_provider.now_utc()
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
        request_id=request_id,
    )
    if not saved:
        card_row = _card_repo.get_by_id(card_id)
        return card_row.next_review if card_row else None

    card_row = _card_repo.get_by_id(card_id)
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
    now_str = _time_provider.format_iso(_time_provider.now_utc())

    def reset(conn):
        conn.execute(
            """UPDATE cards SET state=0, step=0, stability=NULL, difficulty=NULL,
               last_review=NULL, next_review=?, reps=0, lapses=0""",
            (now_str,),
        )
        conn.execute(
            """INSERT OR REPLACE INTO settings(key, value)
               SELECT 'learning_reset_revlog_id', CAST(COALESCE(MAX(id), 0) AS TEXT)
               FROM revlog"""
        )

    _adapter.transaction(reset)
    from domain.events import ProgressResetEvent

    _notifier.notify(ProgressResetEvent())


def delete_all_app_data():
    def clear(conn):
        # Related rows (including logs) are removed by foreign-key cascades.
        for table in ("cards", "decks", "folders", "exams", "sqlite_sequence"):
            conn.execute(f"DELETE FROM {table}")
        conn.execute("DELETE FROM settings WHERE key = 'learning_reset_revlog_id'")

    _adapter.transaction(clear)
    from domain.events import DataClearedEvent

    _notifier.notify(DataClearedEvent())


def get_setting(key, default=None):
    return _settings_repo.get(key, default)


def set_setting(key, value):
    _settings_repo.set(key, value)


# --- Exam Schedule & Vocabulary Adjustments ---


def parse_input_datetime(date_str):
    return _time_provider.parse_iso(date_str)


def distribute_exam_cards(exam_id, conn=None):
    return _exam_scheduler.distribute(
        exam_id, None, _time_provider.now_utc(), conn=conn
    )


def process_expired_exams():
    _exam_scheduler.process_expired(_time_provider.now_utc())


def get_all_exams():
    exams = _exam_scheduler.get_all_exams()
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
    exam_id = _exam_scheduler.create_exam(
        name, date_str, deck_ids or [], folder_ids or []
    )
    utc_dt = _exam_scheduler.parse_user_datetime(date_str)
    from domain.events import ExamCreatedEvent

    if utc_dt is not None:
        _notifier.notify(ExamCreatedEvent(name=name, date=utc_dt))
    return exam_id


def delete_exam(exam_id):
    exam_name = _exam_scheduler.get_exam_name(exam_id)
    _exam_scheduler.delete_exam(exam_id)
    if exam_name:
        from domain.events import ExamDeletedEvent

        _notifier.notify(ExamDeletedEvent(name=exam_name))


def import_exams_csv(csv_text):
    count = _exam_scheduler.import_exams_csv(csv_text)
    if count:
        from domain.events import ExamsImportedEvent

        _notifier.notify(ExamsImportedEvent(count=count))
    return count


def import_exams_csv_detailed(csv_text: str) -> tuple[int, list[str]]:
    count, skipped = _exam_scheduler.import_exams_csv_detailed(csv_text)
    if count:
        from domain.events import ExamsImportedEvent

        _notifier.notify(ExamsImportedEvent(count=count))
    return count, skipped


def validate_fsrs_weights(weights):
    """Validate weights against the installed FSRS implementation."""
    _fsrc_scheduler.validate_parameters(tuple(weights))


def get_today_cards(only_exams=True):
    due = _exam_scheduler.get_today_cards(
        only_exams, _time_provider.now_utc(), _get_daily_new_limit()
    )
    return StudyCardsResult(
        [_card_to_dict(c) for c in due.new_cards],
        [_card_to_dict(c) for c in due.due_cards],
        due.next_due_at,
    )


def get_today_summary_stats():
    return _exam_scheduler.get_today_summary_stats(
        _time_provider.now_utc(), _get_daily_new_limit()
    )


def stream_revlog_csv(batch_size: int = 1000) -> Iterator[str]:
    """Yield revlog CSV lines in batches to keep memory bounded."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["card_id", "review_time", "review_rating", "review_state", "review_duration"]
    )
    yield buf.getvalue()

    last_id = 0
    while True:
        rows = _adapter.execute(
            """
            SELECT id, card_id, review_time, review_rating, review_state, review_duration
            FROM revlog
            WHERE id > ?
            ORDER BY id ASC
            LIMIT ?
            """,
            (last_id, batch_size),
        )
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
    pass
