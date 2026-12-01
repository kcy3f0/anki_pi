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
            lambda conn: (
                conn.execute(
                    "INSERT INTO exams(name,date) VALUES(?,?)",
                    ("same day", (self.now + timedelta(seconds=30)).isoformat()),
                ).lastrowid
            )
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

    def test_fsrs_guards_state_zero_when_reps_positive(self):
        scheduler = FsrcSchedulerImpl()
        with_stats = CardState(
            1, 0, 0, 4.0, 5.0, self.now - timedelta(days=1), self.now, 2, 0
        )
        res_stats = scheduler.review(with_stats, 3, self.now, 0.9)
        self.assertGreater(res_stats.next_review, self.now)

        without_stats = CardState(1, 0, 0, None, None, None, self.now, 1, 0)
        res_no_stats = scheduler.review(without_stats, 3, self.now, 0.9)
        self.assertGreater(res_no_stats.next_review, self.now)

    def test_exam_scheduler_uses_explicit_now_for_day_cutoff_and_utc8_distribute(self):
        # 18:00 UTC = 02:00 UTC+8 (before 04:00 rollover); 22:00 UTC = 06:00 UTC+8 (after rollover)
        fixed_now = datetime(2026, 9, 9, 18, 0, tzinfo=timezone.utc)
        self.time.set_now(fixed_now)
        c1, _ = self.cards.add("rollover-card", "meaning", "recognize", [self.deck])
        # Mark card as reviewed, due at 21:00 UTC (= 05:00 UTC+8 next study day)
        due_dt = datetime(2026, 9, 9, 21, 0, tzinfo=timezone.utc)
        self.adapter.execute(
            "UPDATE cards SET reps=1, state=2, next_review=? WHERE id=?",
            (due_dt.isoformat(), c1),
        )
        # Passing explicit `now` after 20:00 UTC (next study day) must see c1 as due
        after_rollover = datetime(2026, 9, 9, 20, 30, tzinfo=timezone.utc)
        due_after = self.scheduler.get_due_cards(
            {"deck_id": self.deck}, after_rollover, 0
        )
        self.assertEqual([c.id for c in due_after.due_cards], [c1])
        # Passing `now` before 20:00 UTC must NOT see c1 (due next study day) as due
        due_before = self.scheduler.get_due_cards({"deck_id": self.deck}, fixed_now, 0)
        self.assertEqual(due_before.due_cards, [])
        stats_after = self.scheduler.get_today_summary_stats(after_rollover, 0)
        self.assertEqual(stats_after["general_due_count"], 1)

    def test_late_card_addition_via_add_import_and_update_distributes_before_exam(self):
        exam_date = (self.now + timedelta(days=12)).isoformat()
        self.scheduler.create_exam("Late Exam", exam_date, deck_ids=[self.deck])
        cutoff = self.now + timedelta(days=5)  # exam_date - 7 days

        # 1. Single card add()
        added_ids = []
        for i in range(12):
            cid, _ = self.cards.add(
                f"late_single_{i}", "meaning", "recognize", [self.deck]
            )
            added_ids.append(cid)
        scheduled_dates = set()
        for cid in added_ids:
            card = self.cards.get_by_id(cid)
            assert card is not None
            dt = self.time.parse_iso(card.next_review)
            assert dt is not None
            self.assertLess(dt, cutoff)
            scheduled_dates.add(dt.date())
        self.assertGreater(len(scheduled_dates), 1)

        # 2. import_csv()
        csv_text = "\n".join(f"late_csv_{i},m_{i}" for i in range(15))
        self.cards.import_csv(csv_text, [self.deck], "recognize")
        csv_rows, _ = self.cards.list(
            {"deck_id": self.deck}, search="late_csv_", limit=20
        )
        csv_dates = set()
        for row in csv_rows:
            dt = self.time.parse_iso(row.next_review)
            assert dt is not None
            self.assertLess(dt, cutoff)
            csv_dates.add(dt.date())
        self.assertGreater(len(csv_dates), 1)

        # 3. update() moving an unlearned card from another deck into exam deck
        other_deck = self.decks.create_deck("Other")
        moved_id, _ = self.cards.add("late_moved", "m", "recognize", [other_deck])
        self.adapter.execute(
            "UPDATE cards SET next_review = ? WHERE id = ?",
            ((self.now + timedelta(days=30)).isoformat(), moved_id),
        )
        self.cards.update(moved_id, "late_moved", "m", "recognize", [self.deck])
        moved_card = self.cards.get_by_id(moved_id)
        assert moved_card is not None
        moved_dt = self.time.parse_iso(moved_card.next_review)
        assert moved_dt is not None
        self.assertLess(moved_dt, cutoff)

    def test_back_length_limit_enforced_on_add_update_and_merge(self):
        long_back = "a" * 10001
        with self.assertRaises(ValueError):
            self.cards.add("too-long-back", long_back, "recognize", [self.deck])

        cid, _ = self.cards.add("merge-limit", "b" * 6000, "recognize", [self.deck])
        with self.assertRaises(ValueError):
            self.cards.add("merge-limit", "c" * 5000, "recognize", [self.deck])
        with self.assertRaises(ValueError):
            self.cards.update(cid, "merge-limit", long_back, "recognize", [self.deck])

    def test_get_all_exams_active_only_and_process_expired_dedup_overlap(self):
        deck_b = self.decks.create_deck("B")
        c1, _ = self.cards.add(
            "shared_exam_word", "m", "recognize", [self.deck, deck_b]
        )
        past_1 = (self.now - timedelta(days=2)).isoformat()
        past_2 = (self.now - timedelta(days=1)).isoformat()
        future_date = (self.now + timedelta(days=10)).isoformat()

        self.scheduler.create_exam("Past 1", past_1, deck_ids=[self.deck])
        self.scheduler.create_exam("Past 2", past_2, deck_ids=[self.deck, deck_b])
        future_id = self.scheduler.create_exam(
            "Future", future_date, deck_ids=[self.deck, deck_b]
        )

        # Fast-path: calling process_expired before any exam expires returns []
        self.scheduler.process_expired(self.now - timedelta(days=5))

        # Active only before processing excludes expired exams
        active_before = self.scheduler.get_all_exams(active_only=True)
        self.assertEqual([e.id for e in active_before], [future_id])
        self.assertEqual(len(self.scheduler.get_all_exams(active_only=False)), 3)

        plans = self.scheduler.process_expired(self.now)
        # Overlap between Past 1 and Past 2 on self.deck must distribute c1 only once
        self.assertEqual([p.card_id for p in plans], [c1])
        # Second call hits fast-path and returns []
        self.assertEqual(self.scheduler.process_expired(self.now), [])


if __name__ == "__main__":
    unittest.main()
