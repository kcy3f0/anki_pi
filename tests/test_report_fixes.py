"""Regression coverage for the verified review findings; no production DB."""

import unittest
import os
import tempfile
from datetime import datetime, timedelta, timezone

from adapters.memory_adapter import InMemoryAdapter
from domain.models import CardState
from domain.time_provider import FixedTimeProvider
from repos.card_repo import CardRepoImpl
from repos.folder_deck_repo import FolderDeckRepoImpl
from repos.settings_repo import SettingsRepoImpl
from schedulers.exam_scheduler import ExamSchedulerImpl
from schedulers.fsrc_scheduler import FsrcSchedulerImpl

# Legacy import notification code may import the facade. Keep even that path
# isolated until its side effects have been moved out of the repository.
_test_directory = tempfile.TemporaryDirectory(prefix="anki_report_")
if "database" not in __import__("sys").modules:
    os.environ["DATABASE_PATH"] = os.path.join(_test_directory.name, "test.db")
    os.environ["DISCORD_WEBHOOK_URL"] = ""


class ReportRegressionTests(unittest.TestCase):
    def setUp(self):
        self.adapter = InMemoryAdapter()
        self.now = datetime(2026, 9, 9, 10, tzinfo=timezone.utc)
        self.time = FixedTimeProvider(self.now)
        self.cards = CardRepoImpl(self.adapter, self.time)
        self.decks = FolderDeckRepoImpl(self.adapter, self.time)
        self.settings = SettingsRepoImpl(self.adapter)
        self.scheduler = ExamSchedulerImpl(
            self.adapter, self.cards, self.decks, self.settings, self.time
        )
        self.deck = self.decks.create_deck("A")

    def tearDown(self):
        self.adapter.close()

    def test_deleting_deck_preserves_cards_and_history_as_promised(self):
        card, _ = self.cards.add("word", "back", "recognize", [self.deck])
        orphan, _ = self.cards.add("orphan", "back", "recognize", [])
        self.adapter.execute(
            "INSERT INTO revlog(card_id,review_time,review_rating,review_state) VALUES(?,?,3,0)",
            (card, self.now.isoformat()),
        )
        self.decks.delete_deck(self.deck)
        self.assertIsNotNone(self.cards.get_by_id(card))
        self.assertIsNotNone(self.cards.get_by_id(orphan))
        self.assertEqual(len(self.adapter.execute("SELECT * FROM revlog")), 1)

    def test_folder_listing_counts_shared_card_once(self):
        folder = self.decks.create_folder("F")
        self.decks.update_deck(self.deck, "A", [folder])
        second = self.decks.create_deck("B", [folder])
        card, _ = self.cards.add("word", "back", "recognize", [self.deck, second])
        rows, total = self.cards.list({"folder_id": folder}, limit=1)
        self.assertEqual(total, 1)
        self.assertEqual([row.id for row in rows], [card])
        self.assertEqual(self.cards.list({"folder_id": folder}, page=2, limit=1)[0], [])

    def test_long_back_preserved_and_long_front_rejected_without_merge(self):
        card, _ = self.cards.add("x" * 500, "b" * 501, "recognize", [self.deck])
        self.assertEqual(self.cards.get_by_id(card).back, "b" * 501)
        with self.assertRaises(ValueError):
            self.cards.add("x" * 501, "unexpected merge", "recognize", [self.deck])
        with self.assertRaises(ValueError):
            self.cards.update(card, "x" * 501, "changed", "recognize", [self.deck])
        self.assertEqual(self.cards.get_by_id(card).back, "b" * 501)

    def test_csv_rejects_long_front_without_partial_import(self):
        with self.assertRaises(ValueError):
            self.cards.import_csv(
                "valid,back\n" + "x" * 501 + ",back", [self.deck], "recognize"
            )
        self.assertEqual(self.cards.list({})[1], 0)

    def test_new_allowance_can_be_used_in_selected_deck(self):
        self.cards.add("first", "back", "recognize", [self.deck])
        second = self.decks.create_deck("B")
        card, _ = self.cards.add("second", "back", "recognize", [second])
        due = self.scheduler.get_due_cards({"deck_id": second}, self.now, 1)
        self.assertEqual([row.id for row in due.new_cards], [card])

    def test_same_day_exam_schedules_late_card_before_exam(self):
        card, _ = self.cards.add("word", "back", "recognize", [self.deck])
        self.adapter.execute(
            "UPDATE cards SET reps=2, next_review=? WHERE id=?",
            ((self.now + timedelta(days=10)).isoformat(), card),
        )
        exam = self.adapter.transaction(
            lambda conn: conn.execute(
                "INSERT INTO exams(name,date) VALUES(?,?)",
                ("same day", (self.now + timedelta(seconds=30)).isoformat()),
            ).lastrowid
        )
        self.adapter.execute("INSERT INTO exam_decks VALUES(?,?)", (exam, self.deck))
        plans = self.scheduler.distribute(exam, now=self.now)
        self.assertEqual(len(plans), 1)
        self.assertGreaterEqual(plans[0].next_review, self.now)
        self.assertLess(plans[0].next_review, self.now + timedelta(seconds=30))

    def test_exam_cap_with_less_than_one_day_remaining(self):
        card = CardState(
            1, 2, 0, 10.0, 3.0, self.now - timedelta(days=5), self.now, 3, 0
        )
        for remaining in (timedelta(hours=10), timedelta(seconds=30)):
            cutoff = self.now + remaining
            result = FsrcSchedulerImpl().review(card, 3, self.now, 0.9, cutoff)
            self.assertGreater(result.next_review, self.now)
            self.assertLess(result.next_review, cutoff)

    def test_invalid_dates_return_none(self):
        for value in ("2026.09.09", "2026-09-09T10:00:00+99:99", "bad", ""):
            with self.subTest(value=value):
                self.assertIsNone(self.time.parse_iso(value))
        self.assertEqual(
            self.time.parse_iso("2026-09-09T18:00:00.1234567+08:00"),
            self.now.replace(microsecond=123456),
        )

    def test_memory_execute_is_not_rolled_back_by_later_transaction(self):
        self.adapter.execute("INSERT INTO settings VALUES('committed','value')")

        def fail(conn):
            conn.execute("INSERT INTO settings VALUES('later','value')")
            raise ValueError("rollback")

        with self.assertRaises(ValueError):
            self.adapter.transaction(fail)
        self.assertEqual(self.settings.get("committed"), "value")
        self.assertIsNone(self.settings.get("later"))


if __name__ == "__main__":
    unittest.main()
