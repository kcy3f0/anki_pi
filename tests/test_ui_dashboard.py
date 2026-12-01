from __future__ import annotations

import atexit
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

if "database" not in sys.modules:
    _db_file = tempfile.NamedTemporaryFile(
        prefix="anki_pi_ui_dash_", suffix=".db", delete=False
    )
    _db_file.close()
    os.environ["DATABASE_PATH"] = _db_file.name
    os.environ["DISCORD_WEBHOOK_URL"] = ""

    def _cleanup_test_database() -> None:
        try:
            if os.path.exists(_db_file.name):
                os.unlink(_db_file.name)
        except OSError:
            pass

    atexit.register(_cleanup_test_database)

from app import app  # noqa: E402
import database as db  # noqa: E402

ROOT_DIR = Path(__file__).resolve().parent.parent
STATIC_CSS_DIR = ROOT_DIR / "static" / "css"
TEMPLATES_DIR = ROOT_DIR / "templates"


class DashboardUiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._prev_testing = app.config.get("TESTING", False)
        self._prev_csrf = app.config.get("WTF_CSRF_ENABLED", True)
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        self.client = app.test_client()
        db.delete_all_app_data()
        db.set_setting("daily_new_limit", "0")

    def tearDown(self) -> None:
        db.delete_all_app_data()
        db.set_setting("daily_new_limit", "0")
        app.config.update(TESTING=self._prev_testing, WTF_CSRF_ENABLED=self._prev_csrf)

    def test_dashboard_css_exists_and_defines_editorial_selectors(self) -> None:
        css_path = STATIC_CSS_DIR / "dashboard.css"
        self.assertTrue(css_path.is_file(), "static/css/dashboard.css must exist")
        css = css_path.read_text(encoding="utf-8")
        for selector in (
            ".today-hub",
            ".today-celebration",
            ".folder-group",
            ".folder-group-header",
            ".folder-decks-disclosure",
            ".folder-disclosure-summary",
            ".deck-row",
            ".exam-summary-card",
        ):
            self.assertIn(selector, css)

    def test_owned_templates_contain_no_fontawesome_or_inline_confirm(self) -> None:
        for name in ("index.html", "_deck_item.html", "_card_modals.html"):
            content = (TEMPLATES_DIR / name).read_text(encoding="utf-8")
            self.assertNotIn("fa-", content, msg=f"{name} must not contain fa- classes")
            self.assertNotIn(
                'onsubmit="return confirm',
                content,
                msg=f"{name} must not contain inline onsubmit confirm",
            )

    def test_dashboard_renders_today_hub_folders_decks_exams_and_confirm_attrs(
        self,
    ) -> None:
        folder_id = db.create_folder("TOEIC Core")
        deck_in_folder = db.create_deck("Unit 1", [folder_id])
        unassigned_deck = db.create_deck("Loose Deck")
        db.add_card("ephemeral", "短暫的", "recognize", [deck_in_folder])
        db.add_card("resilient", "有韌性的", "spell", [unassigned_deck])
        exam_date = (datetime.now(timezone.utc) + timedelta(days=4)).isoformat()
        db.create_exam("Midterm Quiz", exam_date, deck_ids=[deck_in_folder])

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        self.assertIn("css/dashboard.css?v=", html)
        self.assertIn("<svg", html)
        self.assertNotIn("fa-", html)
        self.assertNotIn('onsubmit="return confirm', html)
        self.assertIn('role="progressbar"', html)
        self.assertIn('aria-valuenow="', html)
        self.assertIn('<input type="hidden" name="source" value="index">', html)
        self.assertRegex(html, r'id="add-folder-modal"[^>]*\binert\b')
        self.assertRegex(html, r'id="add-deck-modal"[^>]*\binert\b')
        self.assertRegex(html, r'id="add-card-modal"[^>]*\binert\b')
        self.assertNotIn('for="add-card-modal-decks"', html)
        self.assertNotIn('for="import-cards-modal-decks"', html)

        for expected in (
            'class="today-hub"',
            'class="folder-group"',
            'class="folder-group-header"',
            'class="folder-decks-disclosure" open',
            'class="folder-disclosure-summary"',
            'class="deck-row"',
            'class="exam-summary-card"',
            "data-confirm=",
            'data-confirm-ok="確認刪除"',
            'data-confirm-tone="danger"',
            "TOEIC Core",
            "Unit 1",
            "Loose Deck",
            "Midterm Quiz",
        ):
            self.assertIn(expected, html)

    def test_dashboard_today_hub_shows_celebration_when_empty(self) -> None:
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("today-celebration", html)
        self.assertIn("已完成", html)

    def test_dashboard_today_hub_shows_study_links_when_cards_available(self) -> None:
        db.set_setting("daily_new_limit", "10")
        exam_deck = db.create_deck("Exam Deck")
        general_deck = db.create_deck("General Deck")
        db.add_card("alpha", "阿爾法", "recognize", [exam_deck])
        db.add_card("beta", "貝塔", "recognize", [general_deck])
        exam_date = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
        db.create_exam("Upcoming Exam", exam_date, deck_ids=[exam_deck])

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("/study/today/exams", html)
        self.assertIn("/study/today/general", html)
        self.assertNotIn("today-celebration", html)

    def test_dashboard_folder_and_deck_modal_validation_errors_reopen(self) -> None:
        folder_resp = self.client.post("/folders/add", data={"name": ""})
        self.assertEqual(folder_resp.status_code, 200)
        folder_html = folder_resp.get_data(as_text=True)
        self.assertIn('id="add-folder-modal" class="modal show"', folder_html)
        self.assertIn('aria-hidden="false"', folder_html)
        self.assertIn("請輸入資料夾名稱", folder_html)

        deck_resp = self.client.post("/decks/add", data={"name": ""})
        self.assertEqual(deck_resp.status_code, 200)
        deck_html = deck_resp.get_data(as_text=True)
        self.assertIn('id="add-deck-modal" class="modal show"', deck_html)
        self.assertIn("請輸入牌組名稱", deck_html)

    def test_shared_card_modals_preserve_error_reopen_and_svg_icons(self) -> None:
        add_resp = self.client.post(
            "/cards/add",
            data={
                "front": "retained-front",
                "back": "保留釋義",
                "card_type": "recognize",
            },
        )
        self.assertEqual(add_resp.status_code, 200)
        add_html = add_resp.get_data(as_text=True)
        self.assertIn('id="add-card-modal" class="modal show"', add_html)
        self.assertIn('value="retained-front"', add_html)
        self.assertIn("請至少選擇一個牌組", add_html)
        self.assertIn("<svg", add_html)

        import_resp = self.client.post(
            "/cards/import",
            data={"csv_text": "foo,福", "card_type": "spell"},
        )
        self.assertEqual(import_resp.status_code, 200)
        import_html = import_resp.get_data(as_text=True)
        self.assertIn('id="import-cards-modal" class="modal show"', import_html)
        self.assertIn("請至少選擇一個牌組", import_html)
        self.assertIn("<svg", import_html)


if __name__ == "__main__":
    unittest.main()
