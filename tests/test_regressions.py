from __future__ import annotations

import importlib.util
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from adapters.sqlite_adapter import SqliteAdapter
from domain.models import ExamScope, ScheduledReview
from domain.time_provider import FixedTimeProvider
from repos.card_repo import CardRepoImpl
from repos.folder_deck_repo import FolderDeckRepoImpl
from repos.settings_repo import SettingsRepoImpl
from schedulers.exam_scheduler import ExamSchedulerImpl
from scripts.sqlite_backup import backup_database
from scripts.sqlite_restore import restore_database
from scripts.database_path import resolve_database_path


class PersistenceRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test.db"
        self.adapter = SqliteAdapter(str(self.db_path))
        self.now = datetime(2026, 9, 7, 4, 0, tzinfo=timezone.utc)
        self.repo = CardRepoImpl(self.adapter, FixedTimeProvider(self.now))

    def tearDown(self):
        SqliteAdapter.clear_connections()
        self.temp_dir.cleanup()

    def test_execute_commits_mutating_statements(self):
        self.adapter.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)", ("probe", "saved")
        )
        rows = self.adapter.execute(
            "SELECT value FROM settings WHERE key = ?", ("probe",)
        )
        self.assertEqual(rows, [{"value": "saved"}])

    def test_review_and_revlog_are_persisted_together(self):
        def seed(conn):
            cursor = conn.execute(
                """
                INSERT INTO cards (front, back, next_review, card_type)
                VALUES (?, ?, ?, ?)
                """,
                ("word", "meaning", self.now.isoformat(), "recognize"),
            )
            return cursor.lastrowid

        card_id = self.adapter.transaction(seed)
        review = ScheduledReview(
            next_review=self.now,
            state=1,
            step=1,
            stability=1.0,
            difficulty=5.0,
            last_review=self.now,
        )
        self.repo.save_review_with_log(
            card_id, review, 1, 0, self.now, 3, 0, request_id="same-request"
        )
        self.repo.save_review_with_log(
            card_id, review, 2, 0, self.now, 3, 1, request_id="same-request"
        )

        card = self.adapter.execute("SELECT reps FROM cards WHERE id = ?", (card_id,))
        logs = self.adapter.execute(
            "SELECT review_rating FROM revlog WHERE card_id = ?", (card_id,)
        )
        self.assertEqual(card[0]["reps"], 1)
        self.assertEqual(logs, [{"review_rating": 3}])

    def test_backup_contains_committed_wal_data(self):
        self.adapter.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)", ("live", "value")
        )
        backup_path = Path(self.temp_dir.name) / "backup.db"
        backup_database(self.db_path, backup_path)
        backup = SqliteAdapter(str(backup_path), auto_init=False)
        try:
            self.assertEqual(
                backup.execute("SELECT value FROM settings WHERE key = ?", ("live",)),
                [{"value": "value"}],
            )
        finally:
            backup.close()

    def test_restore_preserves_snapshot_and_live_connection_remains_valid(self):
        self.adapter.execute("INSERT INTO settings VALUES('version','old')")
        source = Path(self.temp_dir.name) / "source.db"
        backup_database(self.db_path, source)
        self.adapter.execute("UPDATE settings SET value='current'")
        safety = Path(self.temp_dir.name) / "safety.db"
        with closing(sqlite3.connect(self.db_path)) as live:
            restore_database(source, self.db_path, safety)
            self.assertEqual(
                live.execute("SELECT value FROM settings").fetchone()[0], "old"
            )
            self.assertEqual(live.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        snapshot = SqliteAdapter(str(safety), auto_init=False)
        try:
            self.assertEqual(
                snapshot.execute("SELECT value FROM settings")[0]["value"], "current"
            )
        finally:
            snapshot.close()

    def test_invalid_restore_source_never_changes_destination(self):
        source = Path(self.temp_dir.name) / "invalid.db"
        source.write_text("not a database")
        self.adapter.execute("INSERT INTO settings VALUES('version','current')")
        with self.assertRaises(sqlite3.DatabaseError):
            restore_database(
                source, self.db_path, Path(self.temp_dir.name) / "safety.db"
            )
        self.assertEqual(
            self.adapter.execute("SELECT value FROM settings")[0]["value"], "current"
        )

    def test_restore_fails_boundedly_when_destination_is_locked(self):
        source = Path(self.temp_dir.name) / "source.db"
        backup_database(self.db_path, source)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO settings VALUES('unsaved','value')")
            with self.assertRaises((TimeoutError, sqlite3.OperationalError)):
                restore_database(
                    source,
                    self.db_path,
                    Path(self.temp_dir.name) / "safety.db",
                    timeout=0.1,
                )
            conn.commit()
            self.assertEqual(
                conn.execute("SELECT value FROM settings").fetchone()[0], "value"
            )
        finally:
            conn.close()

    def test_database_path_reads_dotenv_and_honors_environment_override(self):
        root = Path(self.temp_dir.name)
        (root / ".env").write_text('DATABASE_PATH="data/custom db.sqlite"\n')
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                resolve_database_path(root), root / "data" / "custom db.sqlite"
            )
        with patch.dict(os.environ, {"DATABASE_PATH": "override.db"}, clear=True):
            self.assertEqual(resolve_database_path(root), root / "override.db")

    def test_day_cutoff_uses_0400_at_utc_plus_8(self):
        before_rollover = datetime(2026, 9, 6, 19, 59, tzinfo=timezone.utc)
        at_rollover = datetime(2026, 9, 6, 20, 0, tzinfo=timezone.utc)
        provider = FixedTimeProvider(before_rollover)
        self.assertEqual(provider.day_cutoff_utc(), at_rollover)
        provider.set_now(at_rollover)
        self.assertEqual(
            provider.day_cutoff_utc(),
            datetime(2026, 9, 7, 20, 0, tzinfo=timezone.utc),
        )

    def test_deck_badge_due_count_matches_study_queue(self):
        time_provider = FixedTimeProvider(self.now)
        folder_deck_repo = FolderDeckRepoImpl(self.adapter, time_provider)
        settings_repo = SettingsRepoImpl(self.adapter)
        scheduler = ExamSchedulerImpl(
            self.adapter,
            self.repo,
            folder_deck_repo,
            settings_repo,
            time_provider,
        )
        deck_id = folder_deck_repo.create_deck("一致性測試")

        def seed(conn):
            card_ids = []
            for front, state, next_review in (
                ("learning-now", 1, self.now),
                ("review-later-today", 2, self.now + timedelta(hours=2)),
            ):
                cursor = conn.execute(
                    """
                    INSERT INTO cards
                        (front, back, next_review, state, reps, card_type)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        front,
                        "meaning",
                        time_provider.format_iso(next_review),
                        state,
                        1,
                        "recognize",
                    ),
                )
                card_ids.append(cursor.lastrowid)
            conn.executemany(
                "INSERT INTO card_decks (card_id, deck_id) VALUES (?, ?)",
                [(card_id, deck_id) for card_id in card_ids],
            )

        self.adapter.transaction(seed)

        _, unassigned_decks = folder_deck_repo.list_folders_with_decks()
        badge_due_count = next(
            deck.due_count for deck in unassigned_decks if deck.id == deck_id
        )
        study_due_count = len(
            scheduler.get_due_cards(ExamScope(deck_id=deck_id), self.now, 0).due_cards
        )

        self.assertEqual(badge_due_count, study_due_count)

    def test_schema_creates_front_and_revlog_state_time_indexes(self):
        indexes = {
            row["name"]
            for row in self.adapter.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        self.assertIn("idx_cards_front", indexes)
        self.assertIn("idx_revlog_state_time", indexes)

    def test_create_exam_rolls_back_if_distribution_fails(self):
        time_provider = FixedTimeProvider(self.now)
        folder_deck_repo = FolderDeckRepoImpl(self.adapter, time_provider)
        settings_repo = SettingsRepoImpl(self.adapter)
        scheduler = ExamSchedulerImpl(
            self.adapter,
            self.repo,
            folder_deck_repo,
            settings_repo,
            time_provider,
        )
        deck_id = folder_deck_repo.create_deck("Rollback Deck")
        with patch.object(scheduler, "distribute", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                scheduler.create_exam(
                    "Should Rollback",
                    (self.now + timedelta(days=5)).isoformat(),
                    deck_ids=[deck_id],
                )
        self.assertEqual(self.adapter.execute("SELECT * FROM exams"), [])

    def test_import_exams_csv_enforces_row_limit_and_reports_skipped(self):
        time_provider = FixedTimeProvider(self.now)
        folder_deck_repo = FolderDeckRepoImpl(self.adapter, time_provider)
        settings_repo = SettingsRepoImpl(self.adapter)
        scheduler = ExamSchedulerImpl(
            self.adapter,
            self.repo,
            folder_deck_repo,
            settings_repo,
            time_provider,
        )
        folder_deck_repo.create_deck("Valid Deck")
        imported, skipped = scheduler.import_exams_csv_detailed(
            "Midterm,2026-10-01,deck,Valid Deck\nBad,2026-10-01,deck,Missing Deck\n"
        )
        self.assertEqual(imported, 1)
        self.assertEqual(len(skipped), 1)
        too_many = "\n".join("E,2026-10-01,deck,Valid Deck" for _ in range(10001))
        with self.assertRaises(ValueError):
            scheduler.import_exams_csv_detailed(too_many)

    def test_configure_database_switches_db_path_cleanly(self):
        import database as db

        original_path = db._db_path
        alt_path = str(Path(self.temp_dir.name) / "alt.db")
        try:
            db.configure_database(alt_path, webhook_url="")
            self.assertEqual(db._adapter.path, alt_path)
            did = db.create_deck("Switched DB")
            self.assertEqual(db.get_deck_by_id(did)["name"], "Switched DB")
        finally:
            db.configure_database(original_path, webhook_url="")

    def test_thread_local_connection_reuse_and_reset(self):
        conn1 = self.adapter._get_conn()
        conn2 = self.adapter._get_conn()
        self.assertIs(conn1, conn2)

        other_conns: list[sqlite3.Connection] = []

        def worker():
            other_conns.append(self.adapter._get_conn())

        t = threading.Thread(target=worker)
        t.start()
        t.join()
        self.assertEqual(len(other_conns), 1)
        self.assertIsNot(conn1, other_conns[0])

        self.adapter.close()
        conn3 = self.adapter._get_conn()
        self.assertIsNot(conn1, conn3)

    def test_concurrent_begin_immediate_writes_succeed_without_sqlite_busy(self):
        repo = FolderDeckRepoImpl(self.adapter, FixedTimeProvider(self.now))
        errors: list[Exception] = []

        def writer(idx: int):
            try:
                for j in range(10):
                    repo.create_deck(f"concurrent_{idx}_{j}")
            except Exception as exc:  # pragma: no cover - diagnostic capture
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(repo.list_all_decks()), 40)

    def test_optimized_indexes_and_legacy_index_cleanup(self):
        indexes = {
            row["name"]
            for row in self.adapter.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        for dropped in (
            "idx_card_decks_card_id",
            "idx_exam_decks_exam_id",
            "idx_exam_folders_exam_id",
            "idx_cards_state_reps",
        ):
            self.assertNotIn(dropped, indexes)

        for expected in (
            "idx_cards_reps_next_review",
            "idx_exam_decks_deck_id",
            "idx_exam_folders_folder_id",
            "idx_review_requests_created_at",
            "idx_folders_name_unique",
            "idx_decks_name_unique",
        ):
            self.assertIn(expected, indexes)

    def test_compatibility_safe_uniqueness_handles_clean_and_legacy_duplicate_dbs(self):
        repo = FolderDeckRepoImpl(self.adapter, FixedTimeProvider(self.now))
        fid = repo.create_folder("Vocabulary")
        with self.assertRaises(ValueError):
            repo.create_folder("  vocabulary ")
        repo.create_deck("TOEIC", [fid])
        with self.assertRaises(ValueError):
            repo.create_deck(" toeic ")
        did2 = repo.create_deck("IELTS")
        with self.assertRaises(ValueError):
            repo.update_deck(did2, " toeic ")

        # Legacy DB with pre-existing duplicate folder/deck names must still boot safely
        legacy_path = Path(self.temp_dir.name) / "legacy_dups.db"
        raw = sqlite3.connect(legacy_path)
        try:
            raw.execute(
                "CREATE TABLE folders (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL)"
            )
            raw.execute(
                "CREATE TABLE decks (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL)"
            )
            raw.execute(
                "INSERT INTO folders (name) VALUES ('DupFolder'), ('DupFolder')"
            )
            raw.execute("INSERT INTO decks (name) VALUES ('DupDeck'), ('DupDeck')")
            raw.commit()
        finally:
            raw.close()

        with self.assertLogs("adapters.sqlite_adapter", level="WARNING"):
            legacy_adapter = SqliteAdapter(str(legacy_path))
        try:
            legacy_indexes = {
                row["name"]
                for row in legacy_adapter.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                )
            }
            self.assertNotIn("idx_folders_name_unique", legacy_indexes)
            self.assertNotIn("idx_decks_name_unique", legacy_indexes)
        finally:
            legacy_adapter.close()

    def test_review_requests_ttl_cleanup_purges_old_entries(self):
        card_id, _ = self.repo.add("ttl-word", "meaning", "recognize", [])
        old_time = self.now - timedelta(days=8)
        recent_time = self.now - timedelta(days=2)
        self.adapter.execute(
            "INSERT INTO review_requests (request_id, card_id, created_at) VALUES (?, ?, ?)",
            ("stale-req", card_id, old_time.isoformat()),
        )
        self.adapter.execute(
            "INSERT INTO review_requests (request_id, card_id, created_at) VALUES (?, ?, ?)",
            ("recent-req", card_id, recent_time.isoformat()),
        )
        review = ScheduledReview(
            next_review=self.now + timedelta(days=1),
            state=1,
            step=1,
            stability=1.0,
            difficulty=5.0,
            last_review=self.now,
        )
        self.repo.save_review_with_log(
            card_id, review, 1, 0, self.now, 3, 0, request_id="fresh-req"
        )
        remaining = {
            r["request_id"]
            for r in self.adapter.execute("SELECT request_id FROM review_requests")
        }
        self.assertEqual(remaining, {"recent-req", "fresh-req"})

    def test_importing_database_does_not_eagerly_create_default_db_file(self):
        unused_db = Path(self.temp_dir.name) / "unused.db"
        with patch.dict(
            os.environ,
            {"DATABASE_PATH": str(unused_db), "DISCORD_WEBHOOK_URL": ""},
        ):
            spec = importlib.util.spec_from_file_location(
                "_probe_lazy_database",
                Path(__file__).resolve().parent.parent / "database.py",
            )
            assert spec is not None and spec.loader is not None
            probe_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(probe_mod)
            self.assertIsNotNone(probe_mod.parse_db_datetime("2026-09-07T00:00:00Z"))
        self.assertFalse(unused_db.exists())


if __name__ == "__main__":
    unittest.main()
