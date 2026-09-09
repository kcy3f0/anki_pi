from __future__ import annotations

import os
import atexit
import tempfile
import re
import unittest
from unittest.mock import patch

_db_file = tempfile.NamedTemporaryFile(
    prefix="anki_pi_api_", suffix=".db", delete=False
)
_db_file.close()
os.environ["DATABASE_PATH"] = _db_file.name
os.environ["DISCORD_WEBHOOK_URL"] = ""


def _cleanup_test_database():
    try:
        if os.path.exists(_db_file.name):
            os.unlink(_db_file.name)
    except OSError:
        pass


atexit.register(_cleanup_test_database)

from app import app  # noqa: E402
import database as db  # noqa: E402


class EditDeckTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        self.client = app.test_client()
        self.deck = db.create_deck(self.id())
        self.other = db.create_deck(self.id() + " other")
        self.first, _ = db.add_card(
            self.id() + " first", "一", "recognize", [self.deck]
        )
        self.shared, _ = db.add_card(
            self.id() + " shared", "二", "spell", [self.deck, self.other]
        )
        self.outside, _ = db.add_card(
            self.id() + " outside", "三", "recognize", [self.other]
        )

    def tearDown(self):
        db.delete_deck(self.deck)
        db.delete_deck(self.other)

    def cards(self):
        return db._adapter.execute(
            "SELECT * FROM cards WHERE id IN (?, ?, ?) ORDER BY id",
            (self.first, self.shared, self.outside),
        )

    def test_bulk_change_preserves_progress_and_unrelated_cards(self):
        response = self.client.get(f"/decks/edit/{self.deck}")
        self.assertEqual(response.status_code, 200)
        self.assertIn('name="card_type"', response.get_data(as_text=True))
        original = self.cards()
        for mode in ("spell", "recognize"):
            response = self.client.post(
                f"/decks/edit/{self.deck}",
                data={"name": self.id(), "card_type": mode},
            )
            self.assertEqual(response.status_code, 302)
            expected = [dict(card) for card in original]
            for card in expected:
                if card["id"] in (self.first, self.shared):
                    card["card_type"] = mode
            self.assertEqual(self.cards(), expected)

    def test_keep_and_invalid_choice_do_not_change_cards(self):
        original = self.cards()
        for data, status in (
            ({"name": self.id()}, 302),
            ({"name": self.id(), "card_type": ""}, 302),
            ({"name": self.id(), "card_type": "invalid"}, 200),
        ):
            response = self.client.post(f"/decks/edit/{self.deck}", data=data)
            self.assertEqual(response.status_code, status)
            self.assertEqual(self.cards(), original)


class ReviewApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        cls.client = app.test_client()

    def test_rejects_non_numeric_fields(self):
        response = self.client.post(
            "/study/api/review",
            json={"card_id": "bad", "rating": 3, "request_id": "request-1"},
        )
        self.assertEqual(response.status_code, 400)

    def test_passes_idempotency_key_to_review_service(self):
        with patch(
            "app.db.submit_card_review", return_value="2026-09-07T00:00:00+00:00"
        ) as submit:
            response = self.client.post(
                "/study/api/review",
                json={"card_id": 1, "rating": 3, "request_id": "request-1"},
            )
        self.assertEqual(response.status_code, 200)
        submit.assert_called_once_with(1, 3, "request-1")


class ReportApiTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        self.client = app.test_client()
        db.delete_all_app_data()
        db.set_setting("daily_new_limit", "0")
        self.deck = db.create_deck("Report test")

    def tearDown(self):
        db.delete_all_app_data()
        db.set_setting("daily_new_limit", "0")

    def test_invalid_add_keeps_input_and_form(self):
        response = self.client.post(
            "/cards/add",
            data={
                "front": "retained-word",
                "back": "retained-meaning",
                "card_type": "spell",
            },
        )
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn('value="retained-word"', body)
        self.assertIn('action="/cards/add"', body)
        self.assertIn("retained-meaning", body)

    def test_import_value_error_keeps_csv_and_selected_deck(self):
        content = "x" * 501 + ",retained"
        response = self.client.post(
            "/cards/import",
            data={
                "csv_text": content,
                "card_type": "spell",
                "decks": str(self.deck),
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(content, response.get_data(as_text=True))

    def test_edit_errors_are_visible(self):
        card, _ = db.add_card("word", "back", "recognize", [self.deck])
        response = self.client.post(
            f"/cards/edit/{card}",
            data={
                "front": "word",
                "back": "back",
                "card_type": "recognize",
            },
        )
        self.assertIn("請至少選擇一個牌組", response.get_data(as_text=True))

    def test_reset_preserves_history_and_renews_new_allowance(self):
        card, _ = db.add_card("word", "back", "recognize", [self.deck])
        db.set_setting("daily_new_limit", "1")
        db.submit_card_review(card, 3, "before-reset")
        db.reset_all_learning_progress()
        self.assertEqual(len(db._adapter.execute("SELECT * FROM revlog")), 1)
        self.assertEqual(len(db.get_study_cards(deck_id=self.deck).new_cards), 1)
        db.submit_card_review(card, 3, "after-reset")
        self.assertEqual(len(db.get_study_cards(deck_id=self.deck).new_cards), 0)

    def test_clear_rolls_back_if_a_later_delete_fails(self):
        card, _ = db.add_card("word", "back", "recognize", [self.deck])
        db._adapter.execute(
            "CREATE TRIGGER reject_deletion BEFORE DELETE ON decks "
            "BEGIN SELECT RAISE(ABORT, 'test failure'); END"
        )
        try:
            with self.assertRaises(Exception):
                db.delete_all_app_data()
            self.assertIsNotNone(db.get_card_by_id(card))
        finally:
            db._adapter.execute("DROP TRIGGER reject_deletion")

    def test_review_notification_contains_front(self):
        card, _ = db.add_card("notification word", "back", "recognize", [self.deck])
        with patch.object(db._notifier, "notify") as notify:
            db.submit_card_review(card, 3, "notification")
        self.assertEqual(notify.call_args.args[0].front, "notification word")

    def test_stale_session_cannot_consume_another_new_card_over_limit(self):
        first, _ = db.add_card("first", "back", "recognize", [self.deck])
        second, _ = db.add_card("second", "back", "recognize", [self.deck])
        db.set_setting("daily_new_limit", "1")
        for card, request_id, status in (
            (first, "first", 200),
            (second, "second", 409),
            (first, "first", 200),
        ):
            response = self.client.post(
                "/study/api/review",
                json={
                    "card_id": card,
                    "rating": 3,
                    "request_id": request_id,
                },
            )
            self.assertEqual(response.status_code, status)
        self.assertEqual(len(db._adapter.execute("SELECT * FROM revlog")), 1)
        self.assertEqual(db.get_card_by_id(second)["reps"], 0)
        self.assertEqual(len(db._adapter.execute("SELECT * FROM review_requests")), 1)

    def test_card_pages_are_bounded_and_homepage_has_shared_forms(self):
        for i in range(51):
            db.add_card(f"page-{i:03}", "back", "recognize", [self.deck])
        response = self.client.get("/cards")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_data(as_text=True).count('title="編輯"'), 50)
        response = self.client.get("/cards?page=2")
        self.assertEqual(response.get_data(as_text=True).count('title="編輯"'), 1)
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn('id="add-card-modal"', response.get_data(as_text=True))

    def test_shared_form_submits_with_csrf_enabled(self):
        app.config["WTF_CSRF_ENABLED"] = True
        try:
            response = self.client.get("/cards")
            token = re.search(
                r'name="csrf_token"[^>]*value="([^"]+)"',
                response.get_data(as_text=True),
            ).group(1)
            response = self.client.post(
                "/cards/add",
                data={
                    "csrf_token": token,
                    "front": "csrf-word",
                    "back": "meaning",
                    "card_type": "recognize",
                    "decks": str(self.deck),
                },
            )
            self.assertEqual(response.status_code, 302)
            self.assertEqual(db.get_all_cards_paged("csrf-word", 1, 50)[1], 1)
        finally:
            app.config["WTF_CSRF_ENABLED"] = False


if __name__ == "__main__":
    unittest.main()
