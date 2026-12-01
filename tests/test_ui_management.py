from __future__ import annotations

import atexit
import html
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

if "database" not in sys.modules:
    _db_file = tempfile.NamedTemporaryFile(
        prefix="anki_pi_ui_mgmt_", suffix=".db", delete=False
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
TEMPLATES_DIR = ROOT_DIR / "templates"
STATIC_CSS_DIR = ROOT_DIR / "static" / "css"

MANAGEMENT_TEMPLATES = (
    "cards.html",
    "exams.html",
    "settings.html",
    "edit_card.html",
    "edit_deck.html",
)

EXPECTED_CARD_DATA_LABELS = (
    "正面 (英文)",
    "背面 (中文)",
    "類型",
    "所屬牌組",
    "下次複習",
    "複習次數 (錯誤)",
    "操作",
)


class ManagementAssetsAndTemplatesStaticTests(unittest.TestCase):
    def test_management_css_exists_and_has_editorial_table_and_responsive_rules(
        self,
    ) -> None:
        css_path = STATIC_CSS_DIR / "management.css"
        self.assertTrue(css_path.is_file(), "static/css/management.css must exist")
        css = css_path.read_text(encoding="utf-8")

        self.assertIn(".data-table", css)
        self.assertIn(".card-front-cell", css)
        self.assertIn("white-space: pre-line;", css)
        self.assertIn("var(--font-serif)", css)
        self.assertIn("tabular-nums", css)
        self.assertIn("@media (max-width: 768px)", css)
        self.assertIn("attr(data-label)", css)
        self.assertNotIn("opacity: 0.72", css)
        self.assertNotIn(".management-toolbar", css)
        self.assertNotIn(".toolbar-buttons", css)
        self.assertIn(".data-table tbody td.card-back-cell", css)

    def test_management_templates_extend_base_import_icons_and_have_no_legacy_patterns(
        self,
    ) -> None:
        for name in MANAGEMENT_TEMPLATES:
            src = (TEMPLATES_DIR / name).read_text(encoding="utf-8")
            self.assertIn('{% extends "base.html" %}', src, name)
            self.assertIn("from '_icons.html' import icon", src, name)
            self.assertIn("css/management.css", src, name)
            self.assertNotRegex(src, r"\bfa-[a-z0-9-]+", f"{name} still has fa-*")
            self.assertNotIn("return confirm", src, f"{name} still has inline confirm")


class ManagementPagesHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self._prev_testing = app.config.get("TESTING", False)
        self._prev_csrf = app.config.get("WTF_CSRF_ENABLED", True)
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=True)
        self.client = app.test_client()
        db.delete_all_app_data()
        db.set_setting("daily_new_limit", "0")
        db.set_setting("desired_retention", "0.9")

    def tearDown(self) -> None:
        db.delete_all_app_data()
        db.set_setting("daily_new_limit", "0")
        db.set_setting("desired_retention", "0.9")
        app.config.update(TESTING=self._prev_testing, WTF_CSRF_ENABLED=self._prev_csrf)

    def _assert_clean_management_page(self, body: str) -> None:
        self.assertIn("css/management.css?v=", body)
        self.assertIn("<svg", body)
        self.assertNotRegex(body, r"\bfa-[a-z0-9-]+")
        self.assertNotIn('onsubmit="return confirm', body)

    def test_cards_page_renders_editorial_table_labels_confirm_modals_and_filters(
        self,
    ) -> None:
        deck_id = db.create_deck("Core Vocab")
        # Add 50 cards first so pagination is rendered and the newest card is on page 1
        extra_ids = []
        for idx in range(50):
            eid, _ = db.add_card(
                f"extra-{idx:02d}", f"釋義-{idx:02d}", "recognize", [deck_id]
            )
            extra_ids.append(eid)
        card_id, _ = db.add_card("ephemeral", "短暫的", "spell", [deck_id])

        response = self.client.get(f"/cards?deck_id={deck_id}&search=e")
        self.assertEqual(response.status_code, 200)
        body = html.unescape(response.get_data(as_text=True))

        self._assert_clean_management_page(body)
        self.assertIn('id="add-card-modal"', body)
        self.assertIn('id="import-cards-modal"', body)
        self.assertNotIn('<input type="hidden" name="source" value="index">', body)
        self.assertIn('for="card-search-input"', body)
        self.assertIn('id="card-search-input"', body)
        self.assertIn("deck-filter-indicator", body)
        self.assertIn("Core Vocab", body)
        self.assertIn('action="/cards"', body)
        self.assertIn('name="deck_id"', body)
        self.assertIn('name="search"', body)
        self.assertIn("card-front-cell", body)

        for label in EXPECTED_CARD_DATA_LABELS:
            self.assertIn(f'data-label="{label}"', body)

        # Edit link preserves deck_id, search, and page on page 2
        page2_resp = self.client.get(f"/cards?deck_id={deck_id}&search=e&page=2")
        self.assertEqual(page2_resp.status_code, 200)
        page2_body = html.unescape(page2_resp.get_data(as_text=True))
        self.assertIn("pagination", page2_body)
        self.assertIn(f"/cards/edit/{card_id}", body)
        self.assertIn(f"deck_id={deck_id}", body)
        self.assertIn("search=e", body)
        self.assertIn(f"/cards/edit/{extra_ids[0]}", page2_body)
        self.assertIn("page=2", page2_body)

        # Confirm dialog attributes on card delete form
        self.assertIn(f'action="/cards/delete/{card_id}"', body)
        self.assertIn("data-confirm=", body)
        self.assertIn('data-confirm-title="刪除記憶卡"', body)
        self.assertIn('data-confirm-ok="確認刪除"', body)
        self.assertIn('data-confirm-tone="danger"', body)

    def test_exams_page_preserves_aria_tabs_forms_progress_and_confirm_delete(
        self,
    ) -> None:
        folder_id = db.create_folder("TOEIC")
        deck_id = db.create_deck("Reading", [folder_id])
        db.add_card("ubiquitous", "無所不在的", "recognize", [deck_id])
        exam_date = (datetime.now(timezone.utc) + timedelta(days=5)).strftime(
            "%Y-%m-%d"
        )
        exam_id = db.create_exam("期中單字考", exam_date, [deck_id], [folder_id])

        response = self.client.get("/exams")
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)

        self._assert_clean_management_page(body)
        self.assertIn('role="tablist"', body)
        self.assertIn('id="tab-btn-manual"', body)
        self.assertIn('id="tab-btn-import"', body)
        self.assertIn('id="manual-tab"', body)
        self.assertIn('id="import-tab"', body)
        self.assertIn('aria-selected="true"', body)

        self.assertIn('name="name"', body)
        self.assertIn('name="date"', body)
        self.assertIn('name="decks"', body)
        self.assertIn('name="folders"', body)
        self.assertIn('name="csv_text"', body)

        self.assertIn("progress-bar-container", body)
        self.assertIn('role="progressbar"', body)
        self.assertIn('aria-valuenow="', body)
        self.assertIn("progress-bar-fill", body)
        self.assertIn(f"/study/exam/{exam_id}", body)
        self.assertIn(f"/study/folder/{folder_id}", body)
        self.assertIn(f"/study/deck/{deck_id}", body)

        self.assertIn(f'action="/exams/delete/{exam_id}"', body)
        self.assertIn("data-confirm=", body)
        self.assertIn('data-confirm-tone="danger"', body)

    def test_exams_import_error_activates_import_tab(self) -> None:
        app.config["WTF_CSRF_ENABLED"] = False
        response = self.client.post("/exams/import", data={"csv_text": ""})
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)

        self.assertRegex(body, r'id="tab-btn-import"[^>]*class="tab-btn active"')
        self.assertRegex(
            body, r'id="import-tab"[^>]*class="tab-content active-content"'
        )
        self.assertIn('role="alert"', body)

        # Also activates #import-tab when active_exam_tab=='import' even with 0 field errors
        from flask import render_template
        from forms import ExamForm, ExamImportForm

        with app.test_request_context("/exams/import"):
            exam_form = ExamForm(formdata=None)
            exam_form.decks.choices = []
            exam_form.folders.choices = []
            rendered = render_template(
                "exams.html",
                exams=[],
                form=exam_form,
                import_form=ExamImportForm(formdata=None),
                active_exam_tab="import",
            )
        self.assertRegex(rendered, r'id="tab-btn-import"[^>]*class="tab-btn active"')
        self.assertRegex(
            rendered, r'id="import-tab"[^>]*class="tab-content active-content"'
        )

    def test_settings_page_preserves_controls_export_and_danger_confirm_tones(
        self,
    ) -> None:
        response = self.client.get("/settings")
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)

        self._assert_clean_management_page(body)
        self.assertIn('id="desired-retention-slider"', body)
        self.assertIn('for="desired-retention-slider"', body)
        self.assertIn('id="desired-retention-value"', body)
        self.assertIn('id="daily_new_limit"', body)
        self.assertIn('id="fsrs_weights"', body)
        self.assertRegex(body, r'<textarea[^>]*id="fsrs_weights"[^>]*></textarea>')
        self.assertIn("/settings/export-revlog", body)

        self.assertRegex(
            body,
            r'<form[^>]*action="/settings/reset-progress"[^>]*data-confirm-tone="warning"',
        )
        self.assertRegex(
            body,
            r'<form[^>]*action="/settings/clear-data"[^>]*data-confirm-tone="danger"',
        )

    def test_edit_card_and_edit_deck_render_editorial_form_sheet_and_preserve_contracts(
        self,
    ) -> None:
        folder_id = db.create_folder("Grammar")
        deck_id = db.create_deck("Phrasal Verbs", [folder_id])
        card_id, _ = db.add_card("abide by", "遵守", "recognize", [deck_id])

        card_resp = self.client.get(
            f"/cards/edit/{card_id}?deck_id={deck_id}&search=abide&page=2"
        )
        self.assertEqual(card_resp.status_code, 200)
        card_body = html.unescape(card_resp.get_data(as_text=True))
        self._assert_clean_management_page(card_body)
        self.assertIn("form-container-card", card_body)
        self.assertIn('name="csrf_token"', card_body)
        self.assertIn('name="front"', card_body)
        self.assertIn('name="back"', card_body)
        self.assertIn('name="card_type"', card_body)
        self.assertIn('name="decks"', card_body)
        self.assertIn(f"deck_id={deck_id}", card_body)
        self.assertIn("search=abide", card_body)
        self.assertIn("page=2", card_body)

        deck_resp = self.client.get(f"/decks/edit/{deck_id}")
        self.assertEqual(deck_resp.status_code, 200)
        deck_body = deck_resp.get_data(as_text=True)
        self._assert_clean_management_page(deck_body)
        self.assertIn("form-container-card", deck_body)
        self.assertIn('name="csrf_token"', deck_body)
        self.assertIn('name="name"', deck_body)
        self.assertIn('name="folders"', deck_body)
        self.assertIn('name="card_type"', deck_body)


if __name__ == "__main__":
    unittest.main()
