from __future__ import annotations

import atexit
import html
import os
import queue
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import requests
from fsrs import Scheduler

if "database" not in sys.modules:
    _db_file = tempfile.NamedTemporaryFile(
        prefix="anki_pi_routes_", suffix=".db", delete=False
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

from app import app, is_safe_url  # noqa: E402
import database as db  # noqa: E402
from domain.events import (  # noqa: E402
    CardReviewedEvent,
    CardsImportedEvent,
    DataClearedEvent,
    ExamCreatedEvent,
    ExamDeletedEvent,
    ExamsImportedEvent,
    ProgressResetEvent,
)
from notifiers.discord_notifier import DiscordNotifier  # noqa: E402


class RouteSecurityAndErrorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._prev_testing = app.config.get("TESTING", False)
        self._prev_csrf = app.config.get("WTF_CSRF_ENABLED", True)
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        self.client = app.test_client()

    def tearDown(self) -> None:
        app.config.update(TESTING=self._prev_testing, WTF_CSRF_ENABLED=self._prev_csrf)

    def test_is_safe_url_allows_only_same_host_http_https(self) -> None:
        with app.test_request_context(base_url="http://localhost:10000/"):
            self.assertTrue(is_safe_url("/cards?page=2"))
            self.assertTrue(is_safe_url("http://localhost:10000/exams"))
            self.assertFalse(is_safe_url(""))
            self.assertFalse(is_safe_url(None))
            self.assertFalse(is_safe_url("https://evil.example/phish"))
            self.assertFalse(is_safe_url("//evil.example/phish"))
            self.assertFalse(is_safe_url("javascript:alert(1)"))

    def test_handle_csrf_error_returns_json_for_api_and_redirects_for_html(
        self,
    ) -> None:
        app.config["WTF_CSRF_ENABLED"] = True

        api_resp = self.client.post(
            "/study/api/review",
            json={"card_id": 1, "rating": 3, "request_id": "csrf-api"},
        )
        self.assertEqual(api_resp.status_code, 400)
        self.assertEqual(api_resp.get_json(), {"error": "CSRF validation failed"})

        html_resp = self.client.post(
            "/folders/add",
            data={"name": "blocked"},
            headers={"Referer": "https://evil.example/attack"},
        )
        self.assertEqual(html_resp.status_code, 302)
        self.assertTrue(html_resp.location.endswith("/"))

    def test_config_enforces_secret_key_in_production_and_static_cache_max_age(
        self,
    ) -> None:
        import importlib
        import config as cfg

        orig_env = {
            k: os.environ.get(k)
            for k in ("SECRET_KEY", "FLASK_ENV", "ANKI_PI_ENV", "FLASK_DEBUG")
        }
        try:
            for env_key in ("FLASK_ENV", "ANKI_PI_ENV"):
                os.environ.pop("SECRET_KEY", None)
                os.environ.pop("FLASK_ENV", None)
                os.environ.pop("ANKI_PI_ENV", None)
                os.environ[env_key] = "production"
                with self.assertRaises(RuntimeError):
                    importlib.reload(cfg)

            # Test-only dummy secret for config reload verification.
            os.environ["SECRET_KEY"] = "prod-secret"  # nosec B105
            os.environ["FLASK_DEBUG"] = "False"
            importlib.reload(cfg)
            self.assertEqual(cfg.Config.SEND_FILE_MAX_AGE_DEFAULT, 3600)
        finally:
            for k, v in orig_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            importlib.reload(cfg)


class FolderDeckCardRoutesTests(unittest.TestCase):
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

    def test_folder_and_deck_add_edit_delete_routes(self) -> None:
        bad_folder = self.client.post("/folders/add", data={"name": ""})
        self.assertEqual(bad_folder.status_code, 200)
        self.assertEqual(db.get_all_folders(), [])

        ok_folder = self.client.post("/folders/add", data={"name": "Unit Folder"})
        self.assertEqual(ok_folder.status_code, 302)
        folders = db.get_all_folders()
        self.assertEqual(len(folders), 1)
        folder_id = folders[0]["id"]

        bad_deck = self.client.post("/decks/add", data={"name": ""})
        self.assertEqual(bad_deck.status_code, 200)
        self.assertEqual(db.get_all_decks(), [])

        ok_deck = self.client.post(
            "/decks/add",
            data={"name": "Unit Deck", "folders": str(folder_id)},
        )
        self.assertEqual(ok_deck.status_code, 302)
        decks = db.get_all_decks()
        self.assertEqual(len(decks), 1)
        deck_id = decks[0]["id"]
        self.assertEqual(db.get_deck_folders(deck_id), [folder_id])

        missing_edit = self.client.get("/decks/edit/999999")
        self.assertEqual(missing_edit.status_code, 302)

        del_deck = self.client.post(f"/decks/delete/{deck_id}")
        self.assertEqual(del_deck.status_code, 302)
        self.assertEqual(db.get_all_decks(), [])

        del_folder = self.client.post(f"/folders/delete/{folder_id}")
        self.assertEqual(del_folder.status_code, 302)
        self.assertEqual(db.get_all_folders(), [])

    def test_cards_filter_edit_import_and_delete_routes(self) -> None:
        deck_a = db.create_deck("Deck Alpha")
        deck_b = db.create_deck("Deck Beta")
        card_a, _ = db.add_card("alpha-word", "阿爾法", "recognize", [deck_a])
        db.add_card("beta-word", "貝塔", "spell", [deck_b])

        filtered = self.client.get(f"/cards?search=alpha&deck_id={deck_a}")
        self.assertEqual(filtered.status_code, 200)
        body = filtered.get_data(as_text=True)
        self.assertIn("alpha-word", body)
        self.assertNotIn("beta-word", body)

        get_edit = self.client.get(
            f"/cards/edit/{card_a}?deck_id={deck_a}&search=alpha&page=2"
        )
        self.assertEqual(get_edit.status_code, 200)
        edit_html = html.unescape(get_edit.get_data(as_text=True))
        self.assertIn("alpha-word", edit_html)
        self.assertIn(f'action="/cards/edit/{card_a}?', edit_html)
        self.assertIn(f"deck_id={deck_a}", edit_html)
        self.assertIn("search=alpha", edit_html)
        self.assertIn("page=2", edit_html)

        post_edit = self.client.post(
            f"/cards/edit/{card_a}?deck_id={deck_a}&search=alpha&page=2",
            data={
                "front": "alpha-updated",
                "back": "更新釋義",
                "card_type": "spell",
                "decks": [str(deck_a), str(deck_b)],
            },
            headers={
                "Referer": (
                    f"http://localhost/cards/edit/{card_a}"
                    f"?deck_id={deck_a}&search=alpha&page=2"
                )
            },
        )
        self.assertEqual(post_edit.status_code, 302)
        redirect_parsed = urlparse(post_edit.location)
        self.assertEqual(redirect_parsed.path, "/cards")
        redirect_qs = parse_qs(redirect_parsed.query)
        self.assertEqual(redirect_qs.get("deck_id"), [str(deck_a)])
        self.assertEqual(redirect_qs.get("search"), ["alpha"])
        self.assertEqual(redirect_qs.get("page"), ["2"])

        post_edit_form_filters = self.client.post(
            f"/cards/edit/{card_a}",
            data={
                "front": "alpha-updated",
                "back": "更新釋義",
                "card_type": "spell",
                "decks": [str(deck_a), str(deck_b)],
                "deck_id": str(deck_b),
                "search": "updated",
                "page": "3",
            },
            headers={"Referer": f"http://localhost/cards/edit/{card_a}"},
        )
        self.assertEqual(post_edit_form_filters.status_code, 302)
        form_redirect_parsed = urlparse(post_edit_form_filters.location)
        self.assertEqual(form_redirect_parsed.path, "/cards")
        form_redirect_qs = parse_qs(form_redirect_parsed.query)
        self.assertEqual(form_redirect_qs.get("deck_id"), [str(deck_b)])
        self.assertEqual(form_redirect_qs.get("search"), ["updated"])
        self.assertEqual(form_redirect_qs.get("page"), ["3"])

        updated = db.get_card_by_id(card_a)
        assert updated is not None
        self.assertEqual(updated["front"], "alpha-updated")
        self.assertEqual(updated["card_type"], "spell")
        self.assertEqual(sorted(updated["deck_ids"]), sorted([deck_a, deck_b]))

        missing_edit = self.client.get("/cards/edit/999999")
        self.assertEqual(missing_edit.status_code, 302)

        imp = self.client.post(
            "/cards/import",
            data={
                "csv_text": "gamma,伽瑪\ndelta,德爾塔",
                "card_type": "recognize",
                "decks": str(deck_a),
            },
        )
        self.assertEqual(imp.status_code, 302)
        _, total = db.get_all_cards_paged("", 1, 50)
        self.assertEqual(total, 4)

        del_card = self.client.post(f"/cards/delete/{card_a}")
        self.assertEqual(del_card.status_code, 302)
        self.assertIsNone(db.get_card_by_id(card_a))


class StudySettingsAndExamRoutesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._prev_testing = app.config.get("TESTING", False)
        self._prev_csrf = app.config.get("WTF_CSRF_ENABLED", True)
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        self.client = app.test_client()
        db.delete_all_app_data()
        db.set_setting("daily_new_limit", "0")
        db.set_setting("desired_retention", "0.9")

    def tearDown(self) -> None:
        db.delete_all_app_data()
        db.set_setting("daily_new_limit", "0")
        db.set_setting("desired_retention", "0.9")
        app.config.update(TESTING=self._prev_testing, WTF_CSRF_ENABLED=self._prev_csrf)

    def test_study_html_and_api_routes(self) -> None:
        folder_id = db.create_folder("Study Folder")
        deck_id = db.create_deck("Study Deck", [folder_id])
        card_id, _ = db.add_card("study-word", "學習", "recognize", [deck_id])
        exam_date = (datetime.now(timezone.utc) + timedelta(days=5)).isoformat()
        exam_id = db.create_exam("Study Exam", exam_date, deck_ids=[deck_id])

        for path in (
            f"/study/deck/{deck_id}",
            f"/study/folder/{folder_id}",
            f"/study/exam/{exam_id}",
            "/study/today/exams",
            "/study/today/general",
        ):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, msg=path)

        for missing_path in (
            "/study/deck/999999",
            "/study/folder/999999",
            "/study/exam/999999",
        ):
            resp = self.client.get(missing_path)
            self.assertEqual(resp.status_code, 302, msg=missing_path)

        for query in (
            f"type=deck&id={deck_id}",
            f"type=folder&id={folder_id}",
            f"type=exam&id={exam_id}",
            "type=today_exams",
            "type=today_general",
        ):
            api_resp = self.client.get(f"/study/api/cards?{query}")
            self.assertEqual(api_resp.status_code, 200, msg=query)
            payload = api_resp.get_json()
            assert payload is not None
            self.assertIn("new_cards", payload)
            self.assertIn("due_cards", payload)

        bad_type = self.client.get("/study/api/cards?type=unknown")
        self.assertEqual(bad_type.status_code, 400)

        for body, expected_status in (
            ({}, 400),
            ({"card_id": 0, "rating": 3, "request_id": "r1"}, 400),
            ({"card_id": card_id, "rating": 3, "request_id": "   "}, 400),
            ({"card_id": card_id, "rating": 3, "request_id": "x" * 65}, 400),
            ({"card_id": card_id, "rating": 5, "request_id": "r2"}, 400),
            ({"card_id": 999999, "rating": 3, "request_id": "r3"}, 404),
        ):
            r = self.client.post("/study/api/review", json=body)
            self.assertEqual(r.status_code, expected_status, msg=repr(body))

    def test_settings_routes_and_revlog_export(self) -> None:
        orig_settings = {
            key: db.get_setting(key)
            for key in ("fsrs_weights", "desired_retention", "daily_new_limit")
        }

        def _restore_settings() -> None:
            for key, value in orig_settings.items():
                if value is None:
                    db._adapter.execute("DELETE FROM settings WHERE key = ?", (key,))
                else:
                    db.set_setting(key, value)

        self.addCleanup(_restore_settings)

        deck_id = db.create_deck("Settings Deck")
        card_id, _ = db.add_card("settings-word", "設定", "recognize", [deck_id])
        db.submit_card_review(card_id, 3, "settings-req-1")

        get_settings = self.client.get("/settings")
        self.assertEqual(get_settings.status_code, 200)

        self.assertEqual(
            self.client.post(
                "/settings", data={"desired_retention": "0.85"}
            ).status_code,
            302,
        )
        self.assertEqual(db.get_setting("desired_retention"), "0.85")

        self.client.post("/settings", data={"desired_retention": "0.50"})
        self.assertEqual(db.get_setting("desired_retention"), "0.85")

        weights_str = ",".join(str(x) for x in Scheduler().parameters)
        self.assertEqual(
            self.client.post(
                "/settings/update-weights", data={"fsrs_weights": weights_str}
            ).status_code,
            302,
        )
        self.assertEqual(db.get_setting("fsrs_weights"), weights_str)

        self.client.post("/settings/update-weights", data={"fsrs_weights": "1,2,3"})
        self.assertEqual(db.get_setting("fsrs_weights"), weights_str)

        self.client.post("/settings/daily-new-limit", data={"daily_new_limit": "15"})
        self.assertEqual(db.get_setting("daily_new_limit"), "15")

        self.client.post("/settings/daily-new-limit", data={"daily_new_limit": "-5"})
        self.assertEqual(db.get_setting("daily_new_limit"), "15")

        self.client.post("/settings/daily-new-limit", data={"daily_new_limit": "0"})
        self.assertEqual(db.get_setting("daily_new_limit"), "0")

        export_resp = self.client.get("/settings/export-revlog")
        self.assertEqual(export_resp.status_code, 200)
        self.assertEqual(export_resp.mimetype, "text/csv")
        self.assertIn("revlog.csv", export_resp.headers.get("Content-Disposition", ""))
        csv_body = export_resp.get_data(as_text=True)
        self.assertIn(
            "card_id,review_time,review_rating,review_state,review_duration", csv_body
        )
        self.assertIn(f"{card_id},", csv_body)

        reset_resp = self.client.post("/settings/reset-progress")
        self.assertEqual(reset_resp.status_code, 302)
        card_after_reset = db.get_card_by_id(card_id)
        assert card_after_reset is not None
        self.assertEqual(card_after_reset["reps"], 0)

        clear_resp = self.client.post("/settings/clear-data")
        self.assertEqual(clear_resp.status_code, 302)
        self.assertEqual(db.get_all_decks(), [])
        self.assertIsNone(db.get_card_by_id(card_id))

    def test_exam_routes_add_import_and_delete(self) -> None:
        deck_id = db.create_deck("Exam Route Deck")
        db.add_card("exam-word", "考試", "recognize", [deck_id])

        exams_page = self.client.get("/exams")
        self.assertEqual(exams_page.status_code, 200)

        future_date = (datetime.now(timezone.utc) + timedelta(days=7)).strftime(
            "%Y-%m-%d"
        )
        missing_scope = self.client.post(
            "/exams/add", data={"name": "No Scope", "date": future_date}
        )
        self.assertEqual(missing_scope.status_code, 200)
        self.assertEqual(db.get_all_exams(), [])

        add_ok = self.client.post(
            "/exams/add",
            data={
                "name": "Midterm",
                "date": future_date,
                "decks": str(deck_id),
            },
        )
        self.assertEqual(add_ok.status_code, 302)
        self.assertEqual(len(db.get_all_exams()), 1)

        import_ok = self.client.post(
            "/exams/import",
            data={"csv_text": f"Final,{future_date},deck,Exam Route Deck"},
        )
        self.assertEqual(import_ok.status_code, 302)
        exams = db.get_all_exams()
        self.assertEqual(len(exams), 2)

        import_empty = self.client.post(
            "/exams/import", data={"csv_text": "bad-row-only"}
        )
        self.assertEqual(import_empty.status_code, 200)
        import_body = import_empty.get_data(as_text=True)
        self.assertIn("匯入失敗", import_body)

        with patch(
            "app.render_template", wraps=__import__("flask").render_template
        ) as rt:
            self.client.post("/exams/import", data={"csv_text": "bad-row-only"})
        self.assertEqual(rt.call_args.kwargs.get("active_exam_tab"), "import")

        del_resp = self.client.post(f"/exams/delete/{exams[0]['id']}")
        self.assertEqual(del_resp.status_code, 302)
        self.assertEqual(len(db.get_all_exams()), 1)


class DiscordNotifierTests(unittest.TestCase):
    def test_validate_webhook_url(self) -> None:
        with self.assertRaises(ValueError):
            DiscordNotifier("")
        with self.assertRaises(ValueError):
            DiscordNotifier("ftp://discord.com/api/webhooks/1/2")
        with self.assertRaises(ValueError):
            DiscordNotifier("/relative/path")

        with self.assertLogs("notifiers.discord_notifier", level="WARNING"):
            custom = DiscordNotifier("https://example.com/hook")
        self.assertEqual(custom.webhook_url, "https://example.com/hook")

        official = DiscordNotifier("https://discord.com/api/webhooks/123/abc")
        self.assertEqual(
            official.webhook_url, "https://discord.com/api/webhooks/123/abc"
        )

    @staticmethod
    def _wait_queue_drained(q: queue.Queue[str], timeout: float = 5.0) -> None:
        done = threading.Event()

        def _join() -> None:
            q.join()
            done.set()

        waiter = threading.Thread(target=_join, daemon=True)
        waiter.start()
        if not done.wait(timeout=timeout):
            raise TimeoutError("Timed out waiting for DiscordNotifier queue to drain")

    def test_format_and_notify_all_event_types_and_errors(self) -> None:
        notifier = DiscordNotifier("https://discord.com/api/webhooks/123/abc")
        now = datetime(2026, 11, 23, 12, 0, tzinfo=timezone.utc)

        events = [
            CardReviewedEvent(
                card_id=1,
                front="resilient",
                rating=3,
                deck_names=["Core"],
                next_review=now,
            ),
            ProgressResetEvent(),
            DataClearedEvent(),
            CardsImportedEvent(imported=4, merged=1),
            ExamCreatedEvent(name="Midterm", date=now),
            ExamDeletedEvent(name="Old Exam"),
            ExamsImportedEvent(count=2),
        ]

        with patch("notifiers.discord_notifier.requests.post") as mock_post:
            for event in events:
                notifier.notify(event)
            self._wait_queue_drained(notifier._queue)
            self.assertEqual(mock_post.call_count, len(events))
            sent_contents = [
                call.kwargs["json"]["content"] for call in mock_post.call_args_list
            ]
            self.assertIn("resilient", sent_contents[0])
            self.assertIn("2026/11/23 20:00", sent_contents[0])
            self.assertIn("重置", sent_contents[1])
            self.assertIn("清空", sent_contents[2])
            self.assertIn("4", sent_contents[3])
            self.assertIn("Midterm", sent_contents[4])
            self.assertIn("2026/11/23", sent_contents[4])
            self.assertIn("Old Exam", sent_contents[5])
            self.assertIn("2", sent_contents[6])

        with (
            patch(
                "notifiers.discord_notifier.requests.post",
                side_effect=requests.RequestException("network down"),
            ),
            self.assertLogs("notifiers.discord_notifier", level="ERROR"),
        ):
            notifier.notify(ProgressResetEvent())
            self._wait_queue_drained(notifier._queue)

        with (
            patch.object(notifier, "_ensure_worker"),
            patch.object(notifier._queue, "put_nowait", side_effect=queue.Full),
            self.assertLogs("notifiers.discord_notifier", level="WARNING"),
        ):
            notifier.notify(ProgressResetEvent())

        self.assertIsNone(notifier._format_event(object()))  # type: ignore[arg-type]


class PhaseBSecurityAndFormTests(unittest.TestCase):
    def setUp(self) -> None:
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        self.client = app.test_client()

    def test_health_csrf_token_and_security_headers(self) -> None:
        with patch("schedulers.exam_scheduler.ExamSchedulerImpl.process_expired") as pe:
            health = self.client.get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.get_json(), {"status": "ok"})
        pe.assert_not_called()

        csrf_resp = self.client.get("/study/api/csrf-token")
        self.assertEqual(csrf_resp.status_code, 200)
        self.assertIn("csrf_token", csrf_resp.get_json())
        self.assertEqual(app.config["WTF_CSRF_TIME_LIMIT"], 28800)

        index_resp = self.client.get("/")
        self.assertEqual(index_resp.status_code, 200)
        self.assertEqual(index_resp.headers.get("Cache-Control"), "no-cache, private")
        csp = index_resp.headers.get("Content-Security-Policy", "")
        self.assertIn("default-src 'self'", csp)
        self.assertIn("script-src 'self'", csp)

    def test_is_safe_url_rejects_backslash_control_chars_and_userinfo(self) -> None:
        with app.test_request_context("/", base_url="http://localhost:10000/"):
            self.assertTrue(is_safe_url("/cards?page=2"))
            self.assertFalse(is_safe_url("/\\evil.example"))
            self.assertFalse(is_safe_url("\\\\evil.example\\phish"))
            self.assertFalse(is_safe_url("\t/cards"))
            self.assertFalse(is_safe_url("http://user@localhost:10000/cards"))

    def test_duplicate_folder_deck_and_settings_validation_preserve_errors(
        self,
    ) -> None:
        db.create_folder("DupFolder")
        dup_f = self.client.post("/folders/add", data={"name": "DupFolder"})
        self.assertEqual(dup_f.status_code, 200)
        self.assertIn("add-folder-modal", dup_f.get_data(as_text=True))
        self.assertIn("已存在", dup_f.get_data(as_text=True))

        db.create_deck("DupDeck")
        dup_d = self.client.post("/decks/add", data={"name": "DupDeck"})
        self.assertEqual(dup_d.status_code, 200)
        self.assertIn("add-deck-modal", dup_d.get_data(as_text=True))
        self.assertIn("已存在", dup_d.get_data(as_text=True))

        bad_w = self.client.post(
            "/settings/update-weights", data={"fsrs_weights": "1.0,2.0"}
        )
        self.assertEqual(bad_w.status_code, 200)
        self.assertIn("1.0,2.0", bad_w.get_data(as_text=True))

        bad_lim = self.client.post(
            "/settings/daily-new-limit", data={"daily_new_limit": "99999"}
        )
        self.assertEqual(bad_lim.status_code, 200)
        self.assertIn("99999", bad_lim.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
