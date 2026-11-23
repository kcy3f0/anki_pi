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

    def test_fsrc_scheduler_is_stateless_and_rejects_non_finite_weights(self):
        scheduler = FsrcSchedulerImpl()
        for bad_weight in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                scheduler.validate_parameters((bad_weight,) + (1.0,) * 20)

        card = CardState(
            1, 2, 0, 5.0, 4.0, self.now - timedelta(days=2), self.now, 1, 0
        )
        custom_weights = (
            0.40255,
            1.18385,
            3.173,
            15.69105,
            7.1949,
            0.5345,
            1.4604,
            0.0046,
            1.54575,
            0.1192,
            1.01925,
            1.9395,
            0.11,
            0.29605,
            2.2698,
            0.2315,
            2.9898,
            0.51655,
            0.6621,
            0.5,
            0.2,
        )
        default_res = scheduler.review(card, 3, self.now, 0.9, parameters=None)
        custom_res = scheduler.review(card, 3, self.now, 0.9, parameters=custom_weights)
        after_res = scheduler.review(card, 3, self.now, 0.9, parameters=None)
        self.assertAlmostEqual(default_res.stability, after_res.stability, places=6)
        self.assertAlmostEqual(default_res.difficulty, after_res.difficulty, places=6)
        self.assertNotAlmostEqual(custom_res.stability, after_res.stability, places=4)
        self.assertFalse(hasattr(scheduler, "_parameters"))

    def test_card_update_rejects_duplicate_front_and_escapes_like_wildcards(self):
        c1, _ = self.cards.add("100% pass", "meaning 1", "recognize", [self.deck])
        c2, _ = self.cards.add("1000 pass", "meaning 2", "recognize", [self.deck])
        with self.assertRaises(ValueError):
            self.cards.update(c2, "100% pass", "changed", "recognize", [self.deck])
        rows, total = self.cards.list({"deck_id": self.deck}, search="100%")
        self.assertEqual(total, 1)
        self.assertEqual([r.id for r in rows], [c1])

    def test_next_due_at_excludes_future_new_cards_when_daily_limit_exhausted(self):
        c1, _ = self.cards.add("done-today", "back", "recognize", [self.deck])
        c2, _ = self.cards.add("future-new", "back", "recognize", [self.deck])
        self.adapter.execute(
            "INSERT INTO revlog(card_id, review_time, review_rating, review_state) VALUES (?, ?, 3, 0)",
            (c1, self.now.isoformat()),
        )
        self.adapter.execute("UPDATE cards SET reps=1, state=2 WHERE id=?", (c1,))
        self.adapter.execute(
            "UPDATE cards SET next_review=? WHERE id=?",
            ((self.now + timedelta(minutes=15)).isoformat(), c2),
        )
        due = self.scheduler.get_due_cards({"deck_id": self.deck}, self.now, 1)
        self.assertIsNone(due.next_due_at)

        c3, _ = self.cards.add("future-learning", "back", "recognize", [self.deck])
        expected_due = self.now + timedelta(minutes=10)
        self.adapter.execute(
            "UPDATE cards SET reps=1, state=1, next_review=? WHERE id=?",
            (expected_due.isoformat(), c3),
        )
        due2 = self.scheduler.get_due_cards({"deck_id": self.deck}, self.now, 1)
        self.assertEqual(due2.next_due_at, expected_due.isoformat())

    def test_format_iso_normalizes_non_utc_to_utc(self):
        taipei_dt = datetime(2026, 9, 9, 18, 0, tzinfo=timezone(timedelta(hours=8)))
        self.assertEqual(self.time.format_iso(taipei_dt), "2026-09-09T10:00:00+00:00")

    def test_get_today_cards_and_summary_stats_match_for_shared_cards(self):
        general_deck = self.decks.create_deck("General")
        shared, _ = self.cards.add(
            "shared", "back", "recognize", [self.deck, general_deck]
        )
        only_gen, _ = self.cards.add("only-gen", "back", "recognize", [general_deck])
        exam_date = (self.now + timedelta(days=3)).isoformat()
        self.scheduler.create_exam("Midterm", exam_date, deck_ids=[self.deck])

        stats = self.scheduler.get_today_summary_stats(self.now, 0)
        exam_today = self.scheduler.get_today_cards(True, self.now, 0)
        gen_today = self.scheduler.get_today_cards(False, self.now, 0)

        self.assertEqual(stats["exam_new_count"], len(exam_today.new_cards))
        self.assertEqual(stats["general_new_count"], len(gen_today.new_cards))
        self.assertIn(shared, [c.id for c in exam_today.new_cards])
        self.assertNotIn(shared, [c.id for c in gen_today.new_cards])
        self.assertIn(only_gen, [c.id for c in gen_today.new_cards])

    def test_large_batch_over_1000_cards_avoids_sqlite_variable_limit(self):
        csv_lines = "\n".join(f"bulk_{i},meaning_{i}" for i in range(1100))
        imported, merged = self.cards.import_csv(csv_lines, [self.deck], "recognize")
        self.assertEqual((imported, merged), (1100, 0))
        due = self.scheduler.get_due_cards({"deck_id": self.deck}, self.now, 0)
        self.assertEqual(len(due.new_cards), 1100)
        rows, total = self.cards.list({"deck_id": self.deck}, limit=1100)
        self.assertEqual((len(rows), total), (1100, 1100))


if __name__ == "__main__":
    unittest.main()
