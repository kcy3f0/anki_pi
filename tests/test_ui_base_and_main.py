from __future__ import annotations

import atexit
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

if "database" not in sys.modules:
    _db_file = tempfile.NamedTemporaryFile(
        prefix="anki_pi_ui_base_", suffix=".db", delete=False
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

from flask import render_template_string  # noqa: E402

from app import app  # noqa: E402

ROOT_DIR = Path(__file__).resolve().parent.parent
STATIC_CSS_DIR = ROOT_DIR / "static" / "css"
TEMPLATES_DIR = ROOT_DIR / "templates"

REQUIRED_ICON_NAMES = [
    "brand",
    "home",
    "calendar",
    "cards",
    "settings",
    "sun",
    "moon",
    "folder",
    "folder-open",
    "folder-plus",
    "plus",
    "import",
    "play",
    "eye",
    "edit",
    "trash",
    "book",
    "search",
    "filter",
    "x",
    "check",
    "alert",
    "info",
    "clock",
    "hourglass",
    "chevron-down",
    "arrow-left",
    "arrow-right",
    "rotate",
    "download",
    "save",
    "keyboard",
    "graduation",
    "bolt",
    "sliders",
    "chevron-left",
    "chevron-right",
]


class DesignTokensAndBaseCssTests(unittest.TestCase):
    def test_legacy_stylesheets_are_deleted(self) -> None:
        self.assertFalse((STATIC_CSS_DIR / "style.css").exists())
        self.assertFalse((STATIC_CSS_DIR / "icons.css").exists())

    def test_tokens_css_defines_editorial_palette_typography_and_reduced_motion(
        self,
    ) -> None:
        tokens_path = STATIC_CSS_DIR / "tokens.css"
        self.assertTrue(tokens_path.is_file(), "static/css/tokens.css must exist")
        css = tokens_path.read_text(encoding="utf-8")

        expected_tokens = [
            "--bg-canvas: #F7F8F5",
            "--bg-surface: #FFFFFF",
            "--bg-inset: #EEF1EC",
            "--ink-primary: #161B18",
            "--ink-secondary: #546159",
            "--brand-accent: #14533C",
            "--brand-accent-hover: #0E3D2C",
            "--brand-accent-tint: #E6F0EC",
            "--mark-cinnabar: #B43B2A",
            "--mark-cinnabar-tint: #FBECE9",
            "--mark-ochre: #A16207",
            "--mark-ochre-tint: #FEF6E6",
            "--mark-cerulean: #1D5F8A",
            "--mark-cerulean-tint: #EAF3FA",
            "--rule-hairline: #D8DFD9",
            "--bg-canvas: #101412",
            "--bg-surface: #171D1A",
            "--bg-inset: #1E2622",
            "--ink-primary: #EDF1EE",
            "--ink-secondary: #95A39B",
            "--brand-accent: #44B287",
            "--brand-accent-hover: #53C296",
            "--brand-accent-tint: rgba(68, 178, 135, 0.14)",
            "--mark-cinnabar: #EA7E6D",
            "--mark-cinnabar-tint: rgba(234, 126, 109, 0.15)",
            "--mark-ochre: #EAB308",
            "--mark-ochre-tint: rgba(234, 179, 8, 0.15)",
            "--mark-cerulean: #60A5FA",
            "--mark-cerulean-tint: rgba(96, 165, 250, 0.15)",
            "--rule-hairline: #596B62",
            "--font-serif:",
            "'Noto Serif TC'",
            "--font-sans:",
            "'Noto Sans TC'",
            "system-ui",
            "--font-mono:",
            "ui-monospace",
            "prefers-reduced-motion: reduce",
        ]
        for token in expected_tokens:
            self.assertIn(token, css)

        self.assertIn("html.dark-mode", css)
        self.assertIn("html.theme-switching", css)

    def test_base_css_provides_shared_components_and_distraction_free_study_mode(
        self,
    ) -> None:
        base_css_path = STATIC_CSS_DIR / "base.css"
        self.assertTrue(base_css_path.is_file(), "static/css/base.css must exist")
        css = base_css_path.read_text(encoding="utf-8")

        required_selectors = [
            ".app-header",
            ".app-nav",
            ".mobile-nav",
            "body.study-page",
            ".flash-container",
            ".flash-message",
            ".btn",
            ".btn-primary",
            ".btn-secondary",
            ".btn-success",
            ".btn-warning",
            ".btn-danger",
            ".btn-outline-primary",
            ".btn-outline-secondary",
            ".btn-outline-danger",
            ".btn-sm",
            ".btn-xs",
            ".btn-lg",
            ".btn-block",
            ".btn-icon",
            ".badge",
            ".badge-due",
            ".badge-new",
            ".badge-spell-type",
            ".badge-recognize-type",
            ".badge-deck-name",
            ".badge-no-deck",
            ".form-group",
            ".form-control",
            ".form-help-text",
            ".checkbox-list",
            ".checkbox-label",
            ".modal",
            ".modal.show",
            ".modal-content",
            ".modal-header",
            ".modal-body",
            ".modal-footer",
            ".close-btn",
            ".empty-state",
            ".pagination",
            ".hidden",
            ".text-danger",
            ".text-muted",
            ".text-sm",
            ".inline-form",
            ".dashboard-header",
            ".dashboard-title",
            ".dashboard-actions",
        ]
        for selector in required_selectors:
            self.assertIn(selector, css)

        self.assertIn("body.study-page .app-footer", css)
        self.assertIn("body.study-page .mobile-nav", css)
        self.assertIn("background-color: var(--bg-canvas);", css)
        self.assertIn("visibility: hidden;", css)
        self.assertIn("visibility: visible;", css)
        self.assertIn("flex-wrap: wrap;", css)
        self.assertIn(".sr-only", css)
        self.assertIn("min-width: 44px;", css)
        self.assertNotRegex(
            css,
            r"\.app-header\s*\{[^}]*transition:\s*background-color",
        )


class IconsMacroTests(unittest.TestCase):
    def test_all_required_icons_render_inline_svg(self) -> None:
        icons_path = TEMPLATES_DIR / "_icons.html"
        self.assertTrue(icons_path.is_file(), "templates/_icons.html must exist")

        with app.test_request_context("/"):
            for name in REQUIRED_ICON_NAMES:
                rendered = render_template_string(
                    "{% from '_icons.html' import icon %}{{ icon(name, 'test-cls') }}",
                    name=name,
                )
                self.assertIn("<svg", rendered, f"Icon '{name}' did not render <svg>")
                self.assertIn('aria-hidden="true"', rendered)
                self.assertIn('viewBox="0 0 24 24"', rendered)
                self.assertIn('stroke-width="1.75"', rendered)
                self.assertIn("test-cls", rendered)


class BaseTemplateChromeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._prev_testing = app.config.get("TESTING", False)
        self._prev_csrf = app.config.get("WTF_CSRF_ENABLED", True)
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=True)
        self.client = app.test_client()

    def tearDown(self) -> None:
        app.config.update(TESTING=self._prev_testing, WTF_CSRF_ENABLED=self._prev_csrf)

    def test_base_html_renders_editorial_chrome_svg_icons_and_confirm_modal(
        self,
    ) -> None:
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)

        self.assertIn("css/tokens.css?v=", html)
        self.assertIn("css/base.css?v=", html)
        self.assertIn("js/main.js?v=", html)
        self.assertNotIn("css/style.css", html)
        self.assertNotIn("css/icons.css", html)

        self.assertIn("js/theme-init.js?v=", html)
        self.assertNotIn("fonts.googleapis.com", html)
        self.assertNotIn("fonts.gstatic.com", html)
        self.assertNotIn("onload=", html)
        self.assertNotRegex(html, r"<script(?![^>]*\bsrc=)[^>]*>")

        self.assertIn('<meta name="csrf-token"', html)
        self.assertIn('id="theme-toggle"', html)
        self.assertIn("icon-sun", html)
        self.assertIn("icon-moon", html)
        self.assertIn("<svg", html)

        # Global accessible confirmation dialog
        self.assertIn('id="confirm-dialog-modal"', html)
        self.assertIn('role="alertdialog"', html)
        self.assertIn('aria-modal="true"', html)
        self.assertIn('aria-hidden="true"', html)
        self.assertRegex(html, r'<div\b[^>]*id="confirm-dialog-modal"[^>]*\binert\b')
        self.assertIn('id="confirm-dialog-title"', html)
        self.assertIn('id="confirm-dialog-message"', html)
        self.assertIn('id="confirm-dialog-cancel"', html)
        self.assertIn('id="confirm-dialog-ok"', html)

    def test_base_template_itself_has_no_fontawesome_or_legacy_css(self) -> None:
        base_source = (TEMPLATES_DIR / "base.html").read_text(encoding="utf-8")
        self.assertNotRegex(base_source, r"\bfa-[a-z0-9-]+")
        self.assertNotIn("style.css", base_source)
        self.assertNotIn("icons.css", base_source)
        self.assertIn("{% block styles %}{% endblock %}", base_source)

    def test_flash_messages_render_with_svg_icons_and_close_button(self) -> None:
        with self.client.session_transaction() as sess:
            sess["_flashes"] = [
                ("success", "操作成功"),
                ("danger", "發生錯誤"),
                ("warning", "請注意"),
                ("info", "提示訊息"),
            ]
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)

        self.assertIn("flash-container", html)
        for category, msg in (
            ("success", "操作成功"),
            ("danger", "發生錯誤"),
            ("warning", "請注意"),
            ("info", "提示訊息"),
        ):
            self.assertIn(f"flash-{category}", html)
            self.assertIn(msg, html)
        self.assertIn("flash-close", html)

        # Check flash-container itself uses inline SVG, not fa-*
        flash_match = re.search(
            r'<div class="flash-container">.*?</div>\s*\n\s*', html, re.DOTALL
        )
        self.assertIsNotNone(flash_match)
        flash_block = html[
            html.index('<div class="flash-container">') : html.index("提示訊息") + 150
        ]
        self.assertIn("<svg", flash_block)
        self.assertNotIn("fa-solid", flash_block)

    def test_checkbox_lists_use_group_role_without_orphan_labels(self) -> None:
        for name in (
            "index.html",
            "exams.html",
            "edit_card.html",
            "edit_deck.html",
            "_card_modals.html",
        ):
            src = (TEMPLATES_DIR / name).read_text(encoding="utf-8")
            self.assertNotRegex(
                src,
                r"<label>\s*[^<]+</label>\s*\r?\n\s*<div class=\"checkbox-list\">",
                msg=f"{name} still has an orphan <label> before .checkbox-list",
            )
            self.assertIn('role="group" aria-labelledby=', src)

    def test_mobile_rwd_and_touch_target_rules_present(self) -> None:
        base_css = (STATIC_CSS_DIR / "base.css").read_text(encoding="utf-8")
        study_css = (STATIC_CSS_DIR / "study.css").read_text(encoding="utf-8")
        mgmt_css = (STATIC_CSS_DIR / "management.css").read_text(encoding="utf-8")

        self.assertIn("max-height: 85dvh;", base_css)
        self.assertIn("font-size: 1rem;", base_css)
        self.assertIn(
            ".theme-btn {\n        width: 44px;\n        height: 44px;\n    }",
            base_css.replace("\r\n", "\n"),
        )
        self.assertIn(
            ".btn-dict {\n        min-height: 44px;", study_css.replace("\r\n", "\n")
        )
        self.assertIn(
            ".card-front-cell {\n        min-width: 0;\n        overflow-wrap: anywhere;\n    }",
            mgmt_css.replace("\r\n", "\n"),
        )


if __name__ == "__main__":
    unittest.main()
