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

    def test_nested_transaction_raises_runtime_error_without_rollback(self):
        repo = FolderDeckRepoImpl(self.adapter, FixedTimeProvider(self.now))

        def outer(conn):
            conn.execute("INSERT INTO decks (name) VALUES ('OuterDeck')")
            with self.assertRaises(RuntimeError):
                self.adapter.execute("INSERT INTO decks (name) VALUES ('InnerDeck')")
            with self.assertRaises(RuntimeError):
                self.adapter.transaction(lambda c: None)

        self.adapter.transaction(outer)
        names = [d.name for d in repo.list_all_decks()]
        self.assertEqual(names, ["OuterDeck"])

    def test_schema_migration_v0_to_v1_backup_indexes_and_normalization(self):
        mig_path = Path(self.temp_dir.name) / "migrate_v0.db"
        raw = sqlite3.connect(mig_path)
        try:
            raw.executescript(
                """
                CREATE TABLE folders (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL);
                CREATE TABLE decks (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL);
                CREATE TABLE cards (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    front TEXT NOT NULL,
                    back TEXT NOT NULL,
                    next_review TEXT NOT NULL,
                    state INTEGER DEFAULT 0,
                    step INTEGER DEFAULT 0,
                    stability REAL,
                    difficulty REAL,
                    last_review TEXT,
                    reps INTEGER DEFAULT 0,
                    lapses INTEGER DEFAULT 0,
                    card_type TEXT DEFAULT 'recognize'
                );
                CREATE TABLE exams (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    date TEXT NOT NULL,
                    processed INTEGER DEFAULT 0
                );
                CREATE INDEX idx_exams_date ON exams(date);
                CREATE INDEX idx_exams_processed ON exams(processed);
                INSERT INTO cards (front, back, next_review, state, reps)
                VALUES ('legacy-tz', 'b1', '2026-06-15T01:00:00+08:00', 1, 0);
                """
            )
            raw.commit()
        finally:
            raw.close()

        adapter = SqliteAdapter(str(mig_path))
        try:
            uv = adapter.execute("PRAGMA user_version")[0]["user_version"]
            self.assertEqual(uv, 1)

            indexes = {
                r["name"]
                for r in adapter.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                )
            }
            self.assertIn("idx_exams_processed_date", indexes)
            self.assertNotIn("idx_exams_date", indexes)
            self.assertNotIn("idx_exams_processed", indexes)

            card = adapter.execute(
                "SELECT next_review, state FROM cards WHERE front = 'legacy-tz'"
            )[0]
            self.assertEqual(card["next_review"], "2026-06-14T17:00:00+00:00")
            self.assertEqual(card["state"], 0)

            backups = list(
                (mig_path.parent / "backups").glob("flashcards_pre_migrate_*.db")
            )
            self.assertEqual(len(backups), 1)
        finally:
            adapter.close()

    def test_process_expired_handles_over_10000_cards_and_eqp_uses_index(self):
        from schedulers.exam_scheduler import ExamSchedulerImpl
        from repos.settings_repo import SettingsRepoImpl

        tp = FixedTimeProvider(self.now)
        fd_repo = FolderDeckRepoImpl(self.adapter, tp)
        s_repo = SettingsRepoImpl(self.adapter)
        sched = ExamSchedulerImpl(self.adapter, self.repo, fd_repo, s_repo, tp)

        deck_id = fd_repo.create_deck("BigExamDeck")
        now_str = tp.format_iso(self.now)

        def _bulk_insert(conn):
            conn.executemany(
                "INSERT INTO cards (front, back, next_review, state, reps) VALUES (?, ?, ?, 0, 0)",
                [(f"big_{i}", "b", now_str) for i in range(10005)],
            )
            conn.executemany(
                "INSERT INTO card_decks (card_id, deck_id) SELECT id, ? FROM cards",
                [(deck_id,)],
            )

        self.adapter.transaction(_bulk_insert)
        past_exam = tp.format_iso(self.now - timedelta(days=1))
        future_exam = tp.format_iso(self.now + timedelta(days=10))
        self.adapter.execute(
            "INSERT INTO exams (name, date, processed) VALUES ('Past', ?, 0)",
            (past_exam,),
        )
        past_id = self.adapter.execute("SELECT last_insert_rowid() AS id")[0]["id"]
        self.adapter.execute(
            "INSERT INTO exam_decks (exam_id, deck_id) VALUES (?, ?)",
            (past_id, deck_id),
        )
        self.adapter.execute(
            "INSERT INTO exams (name, date, processed) VALUES ('Future', ?, 0)",
            (future_exam,),
        )
        future_id = self.adapter.execute("SELECT last_insert_rowid() AS id")[0]["id"]
        self.adapter.execute(
            "INSERT INTO exam_decks (exam_id, deck_id) VALUES (?, ?)",
            (future_id, deck_id),
        )

        plans = sched.process_expired(self.now)
        self.assertEqual(len(plans), 10005)
        past_row = self.adapter.execute(
            "SELECT processed FROM exams WHERE id = ?", (past_id,)
        )[0]
        self.assertEqual(past_row["processed"], 1)

        # Verify get_today_summary_stats query plan uses idx_cards_next_review
        eqp = self.adapter.execute(
            "EXPLAIN QUERY PLAN SELECT 1 FROM cards c WHERE c.next_review <= ?",
            (now_str,),
        )
        details = " ".join(r["detail"] for r in eqp)
        self.assertIn("idx_cards_next_review", details)

    def test_badge_new_count_matches_get_due_cards_and_syncs_on_folder_or_card_move(
        self,
    ):
        from schedulers.exam_scheduler import ExamSchedulerImpl
        from repos.settings_repo import SettingsRepoImpl

        tp = FixedTimeProvider(self.now)
        fd_repo = FolderDeckRepoImpl(self.adapter, tp)
        s_repo = SettingsRepoImpl(self.adapter)
        sched = ExamSchedulerImpl(self.adapter, self.repo, fd_repo, s_repo, tp)

        fid = fd_repo.create_folder("ExamFolder")
        did = fd_repo.create_deck("MovingDeck")
        c_new, _ = self.repo.add("moving-new", "b1", "recognize", [did])
        c_late, _ = self.repo.add("moving-late", "b2", "recognize", [did])
        late_dt = tp.format_iso(self.now + timedelta(days=60))
        self.adapter.execute(
            "UPDATE cards SET reps = 1, state = 2, next_review = ? WHERE id = ?",
            (late_dt, c_late),
        )

        exam_dt = self.now + timedelta(days=5)
        sched.create_exam("FolderExam", tp.format_iso(exam_dt), [], [fid])

        # Move deck into exam folder -> triggers sync for both new and late cards
        fd_repo.update_deck(did, "MovingDeck", [fid])
        late_row = self.adapter.execute(
            "SELECT next_review FROM cards WHERE id = ?", (c_late,)
        )[0]
        self.assertLessEqual(tp.parse_iso(late_row["next_review"]), exam_dt)

        # Future-scheduled new card must not inflate folder/deck new_count badge
        future_new_str = tp.format_iso(self.now + timedelta(days=3))
        self.adapter.execute(
            "UPDATE cards SET next_review = ? WHERE id = ?", (future_new_str, c_new)
        )
        folders, _ = fd_repo.list_folders_with_decks()
        due = sched.get_due_cards({"deck_id": did}, self.now, 0)
        self.assertEqual(folders[0].decks[0].new_count, len(due.new_cards))

        # Adding a late learned card directly to an exam deck pulls next_review before exam
        c_added, _ = self.repo.add("late-added", "b3", "recognize", [])
        self.adapter.execute(
            "UPDATE cards SET reps = 2, state = 2, next_review = ? WHERE id = ?",
            (late_dt, c_added),
        )
        self.repo.update(c_added, "late-added", "b3", "recognize", [did])
        added_row = self.adapter.execute(
            "SELECT next_review FROM cards WHERE id = ?", (c_added,)
        )[0]
        self.assertLessEqual(tp.parse_iso(added_row["next_review"]), exam_dt)

    def test_parse_user_datetime_utc8_and_multiline_csv_and_legacy_state1_quota(self):
        from schedulers.exam_scheduler import ExamSchedulerImpl
        from repos.settings_repo import SettingsRepoImpl
        from domain.study_service import StudyService
        from schedulers.fsrc_scheduler import FsrcSchedulerImpl
        from notifiers.null_notifier import NullNotifier
        from domain.models import DailyNewLimitReached

        tp = FixedTimeProvider(self.now)
        fd_repo = FolderDeckRepoImpl(self.adapter, tp)
        s_repo = SettingsRepoImpl(self.adapter)
        sched = ExamSchedulerImpl(self.adapter, self.repo, fd_repo, s_repo, tp)

        parsed = sched.parse_user_datetime("2026-06-20T14:00")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.isoformat(), "2026-06-20T06:00:00+00:00")

        # Multiline quoted CSV: 5000 logical rows = 10000 physical lines, must succeed
        did = fd_repo.create_deck("MultilineCSV")
        csv_lines = [f'word_{i},"line1\nline2"' for i in range(5000)]
        imported, merged = self.repo.import_csv(
            "\n".join(csv_lines), [did], "recognize"
        )
        self.assertEqual(imported, 5000)
        self.assertEqual(merged, 0)

        # Legacy (state=1, reps=0) card reviewed counts toward daily_new_limit=1
        s_repo.set("daily_new_limit", "1")
        cid1, _ = self.repo.add("legacy-s1-1", "b1", "recognize", [did])
        cid2, _ = self.repo.add("legacy-s1-2", "b2", "recognize", [did])
        self.adapter.execute(
            "UPDATE cards SET state = 1, reps = 0 WHERE id = ?", (cid1,)
        )
        study = StudyService(
            self.adapter,
            self.repo,
            s_repo,
            sched,
            FsrcSchedulerImpl(),
            tp,
            NullNotifier(),
        )
        study.submit_card_review(cid1, 3, request_id="legacy-s1-req-1")
        with self.assertRaises(DailyNewLimitReached):
            study.submit_card_review(cid2, 3, request_id="legacy-s1-req-2")


if __name__ == "__main__":
    unittest.main()
