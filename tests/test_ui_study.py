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
        prefix="anki_pi_ui_study_", suffix=".db", delete=False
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
STUDY_CSS_PATH = ROOT_DIR / "static" / "css" / "study.css"
STUDY_HTML_PATH = ROOT_DIR / "templates" / "study.html"

REQUIRED_STUDY_IDS = [
    "study-wrapper",
    "due-count",
    "new-count",
    "study-error-banner",
    "study-error-text",
    "study-error-retry",
    "study-error-dismiss",
    "study-loading-state",
    "flip-card",
    "card-front-side",
    "card-back-side",
    "front-type-badge",
    "back-type-badge",
    "front-text",
    "back-text",
    "dict-btn",
    "dict-btn-back",
    "spell-panel",
    "spell-input",
    "spell-submit-btn",
    "spell-result",
    "show-answer-panel",
    "btn-show-answer",
    "rating-panel",
    "complete-screen",
    "complete-finished-state",
    "complete-waiting-state",
    "waiting-message",
    "waiting-timer-display",
    "btn-recheck-now",
    "btn-recheck-finished",
]


class StudyPageUiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._prev_testing = app.config.get("TESTING", False)
        self._prev_csrf = app.config.get("WTF_CSRF_ENABLED", True)
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=True)
        self.client = app.test_client()
        db.delete_all_app_data()
        db.set_setting("daily_new_limit", "0")

    def tearDown(self) -> None:
        db.delete_all_app_data()
        db.set_setting("daily_new_limit", "0")
        app.config.update(TESTING=self._prev_testing, WTF_CSRF_ENABLED=self._prev_csrf)

    def test_study_css_implements_dictionary_reveal_sheet_and_rating_accents(
        self,
    ) -> None:
        self.assertTrue(STUDY_CSS_PATH.is_file(), "static/css/study.css must exist")
        css = STUDY_CSS_PATH.read_text(encoding="utf-8")

        required_rules = [
            ".study-sheet",
            'data-revealed="false"',
            'data-prompt-side="front"',
            'data-prompt-side="back"',
            'data-revealed="true"',
            "var(--rule-hairline)",
            "var(--font-serif)",
            ".btn-rating",
            ".btn-again",
            ".btn-hard",
            ".btn-good",
            ".btn-easy",
            ".rating-num",
            ".btn-spinner",
            ".btn-rating.is-loading",
            '#flip-card[data-prompt-side="back"] #dict-btn-back',
            '#flip-card[data-prompt-side="back"][data-revealed="true"] #card-back-side',
        ]
        for rule in required_rules:
            self.assertIn(rule, css)

        self.assertNotIn("rotateY(180deg)", css)
        self.assertNotIn("preserve-3d", css)

    def test_study_routes_render_editorial_sheet_svg_icons_and_preserved_contract(
        self,
    ) -> None:
        folder_id = db.create_folder("Study Folder")
        deck_id = db.create_deck("Study Deck", [folder_id])
        db.add_card("perspicacious", "有洞察力的", "recognize", [deck_id])
        exam_date = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
        exam_id = db.create_exam("Midterm", exam_date, deck_ids=[deck_id])

        route_expectations = [
            (f"/study/deck/{deck_id}", "deck", str(deck_id)),
            (f"/study/folder/{folder_id}", "folder", str(folder_id)),
            (f"/study/exam/{exam_id}", "exam", str(exam_id)),
            ("/study/today/exams", "today_exams", "0"),
            ("/study/today/general", "today_general", "0"),
        ]

        for path, mode_type, mode_id in route_expectations:
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, msg=path)
            html = resp.get_data(as_text=True)

            self.assertIn("css/study.css?v=", html)
            self.assertIn("js/study.js?v=", html)
            self.assertIn('<h1 class="study-header-title">', html)
            self.assertIn('<div class="card-word" id="front-text">', html)
            self.assertIn("rating-spinner", html)
            self.assertIn("Enter", html)
            self.assertRegex(
                html,
                r'<body\b[^>]*class="[^"]*\bstudy-page\b[^"]*"',
                msg=path,
            )
            self.assertIn("<svg", html)
            self.assertNotRegex(html, r"\bfa-[a-z0-9-]+", msg=path)

            self.assertIn(f'data-mode-type="{mode_type}"', html)
            self.assertIn(f'data-mode-id="{mode_id}"', html)

            self.assertIn('class="study-card-container', html)
            self.assertIn('class="study-interaction-panel', html)
            self.assertRegex(
                html,
                r'<div\b[^>]*class="[^"]*\bstudy-sheet\b[^"]*"[^>]*id="flip-card"',
            )
            self.assertIn('data-prompt-side="front"', html)
            self.assertIn('data-revealed="false"', html)

            for dom_id in REQUIRED_STUDY_IDS:
                self.assertIn(f'id="{dom_id}"', html, msg=f"{path} missing #{dom_id}")

            for rating in ("1", "2", "3", "4"):
                self.assertRegex(
                    html,
                    rf'class="[^"]*\bbtn-rating\b[^"]*"[^>]*data-rating="{rating}"',
                    msg=f"{path} missing rating {rating}",
                )

    def test_study_template_uses_icon_macro_and_has_zero_fa_classes(self) -> None:
        source = STUDY_HTML_PATH.read_text(encoding="utf-8")
        self.assertIn("{% from '_icons.html' import icon %}", source)
        self.assertIn("{% block styles %}", source)
        self.assertIn("{% block body_class %}study-page{% endblock %}", source)
        self.assertNotRegex(source, r"\bfa-[a-z0-9-]+")


if __name__ == "__main__":
    unittest.main()
