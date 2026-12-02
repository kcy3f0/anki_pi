from __future__ import annotations

import contextlib
import io
import os
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from adapters.sqlite_adapter import SqliteAdapter
from domain.events import ExamsImportedEvent, ProgressResetEvent
from notifiers.null_notifier import NullNotifier
from scripts import database_path, sqlite_backup, sqlite_restore

ROOT = Path(__file__).resolve().parent.parent


class SqliteBackupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.db_path = self.root / "source.db"
        self.adapter = SqliteAdapter(str(self.db_path))
        self.adapter.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)", ("k", "v")
        )

    def tearDown(self) -> None:
        self.adapter.close()
        SqliteAdapter.clear_connections()
        self.temp_dir.cleanup()

    def test_backup_rejects_invalid_arguments(self) -> None:
        dest = self.root / "backup.db"
        with self.assertRaises(ValueError):
            sqlite_backup.backup_database(self.db_path, dest, timeout=0)
        with self.assertRaises(FileNotFoundError):
            sqlite_backup.backup_database(self.root / "missing.db", dest)
        with self.assertRaises(ValueError):
            sqlite_backup.backup_database(self.db_path, self.db_path)
        dir_dest = self.root / "dir_dest"
        dir_dest.mkdir()
        with self.assertRaises(ValueError):
            sqlite_backup.backup_database(self.db_path, dir_dest)

        empty_src = self.root / "empty.db"
        empty_src.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "empty"):
            sqlite_backup.backup_database(empty_src, dest)

        non_sqlite = self.root / "not_sqlite.db"
        non_sqlite.write_text("hello world", encoding="utf-8")
        with self.assertRaises(sqlite3.DatabaseError):
            sqlite_backup.backup_database(non_sqlite, dest)

    def test_backup_atomic_write_preserves_existing_destination_on_failure(
        self,
    ) -> None:
        dest = self.root / "existing.db"
        sqlite_backup.backup_database(self.db_path, dest)

        corrupt_src = self.root / "corrupt_src.db"
        with contextlib.closing(sqlite3.connect(corrupt_src)) as conn:
            conn.execute("CREATE TABLE big (id INTEGER PRIMARY KEY, payload TEXT)")
            conn.executemany(
                "INSERT INTO big (payload) VALUES (?)",
                [("x" * 500,) for _ in range(50)],
            )
            conn.commit()
        raw = bytearray(corrupt_src.read_bytes())
        # Corrupt page 2+ while preserving the SQLite header on page 1.
        for idx in range(4096, len(raw)):
            raw[idx] = 0xFF
        corrupt_src.write_bytes(bytes(raw))

        with self.assertRaises((sqlite3.DatabaseError, RuntimeError)):
            sqlite_backup.backup_database(corrupt_src, dest)

        with contextlib.closing(sqlite3.connect(dest)) as check_conn:
            self.assertEqual(
                check_conn.execute("PRAGMA integrity_check").fetchone()[0], "ok"
            )
            rows = check_conn.execute(
                "SELECT key, value FROM settings ORDER BY key"
            ).fetchall()
            self.assertEqual(rows, [("k", "v")])
        self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_backup_progress_timeout_removes_new_destination(self) -> None:
        dest = self.root / "timed_out.db"
        real_connect = sqlite3.connect

        class FakeSourceConn:
            def __init__(self, inner: sqlite3.Connection) -> None:
                self._inner = inner

            def backup(
                self,
                target: sqlite3.Connection,
                pages: int = -1,
                progress=None,
                name: str = "main",
                sleep: float = 0.25,
            ) -> None:
                if progress is not None:
                    progress(sqlite3.SQLITE_BUSY, 1, 2)

            def close(self) -> None:
                self._inner.close()

        def fake_connect(database: str | Path, *args, **kwargs):
            conn = real_connect(database, *args, **kwargs)
            if isinstance(database, str) and "?mode=ro" in database:
                return FakeSourceConn(conn)
            return conn

        with (
            patch("scripts.sqlite_backup.sqlite3.connect", side_effect=fake_connect),
            patch("scripts.sqlite_backup.time.monotonic", side_effect=[0.0, 5.0]),
        ):
            with self.assertRaises(TimeoutError):
                sqlite_backup.backup_database(self.db_path, dest, timeout=1.0)

        self.assertFalse(dest.exists())

    def test_backup_integrity_failure_removes_new_destination(self) -> None:
        dest = self.root / "corrupt.db"
        real_connect = sqlite3.connect

        class FakeDstConn:
            def __init__(self, inner: sqlite3.Connection) -> None:
                self._inner = inner

            def __enter__(self) -> FakeDstConn:
                self._inner.__enter__()
                return self

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                self._inner.__exit__(exc_type, exc_val, exc_tb)

            def execute(self, sql: str, *args, **kwargs):
                if "integrity_check" in sql:

                    class FakeCursor:
                        @staticmethod
                        def fetchone() -> tuple[str]:
                            return ("database disk image is malformed",)

                    return FakeCursor()
                return self._inner.execute(sql, *args, **kwargs)

            def close(self) -> None:
                self._inner.close()

        class FakeSrcConn:
            def __init__(self, inner: sqlite3.Connection) -> None:
                self._inner = inner

            def backup(self, target, **kwargs) -> None:
                return None

            def close(self) -> None:
                self._inner.close()

        def fake_connect(database: str | Path, *args, **kwargs):
            conn = real_connect(database, *args, **kwargs)
            if isinstance(database, str) and "?mode=ro" in database:
                return FakeSrcConn(conn)
            return FakeDstConn(conn)

        with patch("scripts.sqlite_backup.sqlite3.connect", side_effect=fake_connect):
            with self.assertRaises(RuntimeError):
                sqlite_backup.backup_database(self.db_path, dest)

        self.assertFalse(dest.exists())

    def test_backup_main_cli_success_and_error(self) -> None:
        dest = self.root / "cli_backup.db"
        sqlite_backup.main([str(self.db_path), str(dest)])
        self.assertTrue(dest.is_file())

        stderr = io.StringIO()
        with (
            contextlib.redirect_stderr(stderr),
            self.assertRaises(SystemExit) as ctx,
        ):
            sqlite_backup.main([str(self.root / "nope.db"), str(dest)])
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("Backup failed:", stderr.getvalue())


class SqliteRestoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.db_path = self.root / "live.db"
        self.adapter = SqliteAdapter(str(self.db_path))
        self.adapter.execute("INSERT INTO settings VALUES ('env', 'live')")

    def tearDown(self) -> None:
        self.adapter.close()
        SqliteAdapter.clear_connections()
        self.temp_dir.cleanup()

    def test_restore_rejects_invalid_paths_and_timeout(self) -> None:
        src = self.root / "src.db"
        safety = self.root / "safety.db"
        sqlite_backup.backup_database(self.db_path, src)

        with self.assertRaises(ValueError):
            sqlite_restore.restore_database(src, self.db_path, safety, timeout=-1)
        with self.assertRaises(ValueError):
            sqlite_restore.restore_database(src, src, safety)
        with self.assertRaises(FileNotFoundError):
            sqlite_restore.restore_database(
                self.root / "missing.db", self.db_path, safety
            )

        dir_dest = self.root / "dir_dest"
        dir_dest.mkdir()
        with self.assertRaises(ValueError):
            sqlite_restore.restore_database(src, dir_dest, safety)

        safety.write_text("existing", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            sqlite_restore.restore_database(src, self.db_path, safety)

    def test_restore_rejects_non_anki_database(self) -> None:
        foreign = self.root / "foreign.db"
        with contextlib.closing(sqlite3.connect(foreign)) as conn:
            conn.execute("CREATE TABLE other (id INTEGER PRIMARY KEY)")
            conn.commit()
        safety = self.root / "safety.db"

        with self.assertRaisesRegex(ValueError, "not an Anki Pi database"):
            sqlite_restore.restore_database(foreign, self.db_path, safety)
        self.assertFalse(safety.exists())
        self.assertEqual(
            self.adapter.execute("SELECT value FROM settings WHERE key = 'env'")[0][
                "value"
            ],
            "live",
        )

    def test_restore_main_cli_success_and_error(self) -> None:
        src = self.root / "src.db"
        sqlite_backup.backup_database(self.db_path, src)
        self.adapter.execute("UPDATE settings SET value = 'updated'")
        safety = self.root / "safety.db"

        sqlite_restore.main([str(src), str(self.db_path), str(safety)])
        self.assertEqual(
            self.adapter.execute("SELECT value FROM settings WHERE key = 'env'")[0][
                "value"
            ],
            "live",
        )
        self.assertTrue(safety.is_file())

        stderr = io.StringIO()
        with (
            contextlib.redirect_stderr(stderr),
            self.assertRaises(SystemExit) as ctx,
        ):
            sqlite_restore.main([str(src), str(self.db_path), str(safety)])
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("Restore failed:", stderr.getvalue())

    def test_restore_cleans_orphan_safety_backup_when_destination_locked(self) -> None:
        src = self.root / "src.db"
        sqlite_backup.backup_database(self.db_path, src)
        safety = self.root / "orphan_safety.db"

        locker = sqlite3.connect(self.db_path)
        try:
            locker.execute("BEGIN IMMEDIATE")
            with self.assertRaises((TimeoutError, sqlite3.OperationalError)):
                sqlite_restore.restore_database(src, self.db_path, safety, timeout=0.2)
            locker.rollback()
        finally:
            locker.close()

        self.assertFalse(safety.exists())


class DatabasePathAndNotifierTests(unittest.TestCase):
    def test_resolve_database_path_ignores_blank_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict(os.environ, {"DATABASE_PATH": "   "}, clear=True):
                self.assertEqual(
                    database_path.resolve_database_path(root),
                    (root / "flashcards.db").resolve(),
                )

    def test_null_notifier_records_and_clears_events(self) -> None:
        notifier = NullNotifier()
        ev1 = ProgressResetEvent()
        ev2 = ExamsImportedEvent(count=3)
        notifier.notify(ev1)
        notifier.notify(ev2)
        self.assertEqual(notifier.get_events(), [ev1, ev2])
        notifier.clear()
        self.assertEqual(notifier.get_events(), [])


class OpsConfigAndScriptsStaticTests(unittest.TestCase):
    def test_requirements_bounds_and_waitress(self) -> None:
        req = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        lines = [
            line.strip()
            for line in req.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertTrue(
            any(line.startswith("waitress>=3.0.0,<4.0.0") for line in lines)
        )
        for line in lines:
            self.assertIn("<", line, f"Missing upper bound in requirements.txt: {line}")

        req_dev = (ROOT / "requirements-dev.txt").read_text(encoding="utf-8")
        for line in req_dev.splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith(("#", "-r ")):
                self.assertIn(
                    "<", line, f"Missing upper bound in requirements-dev.txt: {line}"
                )

    def test_install_sh_production_systemd_and_env(self) -> None:
        content = (ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn("sys.version_info >= (3, 11)", content)
        self.assertIn("FLASK_ENV=production", content)
        self.assertIn("DATABASE_PATH=flashcards.db", content)
        self.assertIn("chmod 600 .env", content)
        self.assertIn(
            'waitress-serve" --host=0.0.0.0 --port=10000 --threads=4 --ident="" --channel-timeout=60 app:app',
            content,
        )
        self.assertIn("Environment=FLASK_ENV=production", content)
        self.assertIn("RestartSec=5", content)
        self.assertIn("TimeoutStopSec=15", content)
        for directive in (
            "NoNewPrivileges=true",
            "PrivateTmp=true",
            "ProtectSystem=strict",
            'ReadWritePaths="$PROJECT_DIR"',
            "RestrictSUIDSGID=true",
            "LockPersonality=true",
            "MemoryMax=512M",
        ):
            self.assertIn(directive, content)

    def test_install_ps1_writes_env_without_utf8_bom(self) -> None:
        content = (ROOT / "install.ps1").read_text(encoding="utf-8")
        self.assertIn("UTF8Encoding($false)", content)
        self.assertIn("WriteAllText", content)
        self.assertNotIn('Out-File -FilePath ".env" -Encoding utf8', content)
        self.assertIn("FLASK_ENV=production", content)
        self.assertIn("waitress-serve.exe", content)
        self.assertIn("Exit 1", content)

    def test_update_sh_hardening_and_systemd_lifecycle(self) -> None:
        content = (ROOT / "update.sh").read_text(encoding="utf-8")
        self.assertIn("[ -d .git ]", content)
        self.assertIn("flashcards_before_restore_", content)
        self.assertIn("systemctl cat anki_pi.service", content)
        self.assertIn("systemctl list-unit-files anki_pi.service", content)
        self.assertNotIn("systemctl list-units --full -all", content)
        self.assertNotIn("pip install --upgrade pip", content)
        self.assertNotIn("ls -t", content)
        self.assertIn("OLD_HEAD", content)
        self.assertIn("rollback_code", content)
        self.assertIn("http://127.0.0.1:10000/health", content)
        self.assertIn("sudo systemctl stop anki_pi", content)
        self.assertIn(
            'waitress-serve" --host=0.0.0.0 --port=10000 --threads=4 --ident="" --channel-timeout=60 app:app',
            content,
        )
        self.assertIn("Environment=FLASK_ENV=production", content)
        self.assertIn("RestartSec=5", content)
        self.assertIn("TimeoutStopSec=15", content)
        self.assertIn("NoNewPrivileges=true", content)
        self.assertLess(
            content.index("systemctl stop anki_pi"), content.index("git pull")
        )

    def test_update_ps1_and_restore_ps1_hardening(self) -> None:
        update_ps1 = (ROOT / "update.ps1").read_text(encoding="utf-8")
        self.assertIn("flashcards_before_restore_*.db", update_ps1)
        self.assertIn("$oldHead", update_ps1)
        self.assertIn("git reset --hard $oldHead", update_ps1)
        self.assertIn("NewGuid()", update_ps1)

        restore_ps1 = (ROOT / "restore.ps1").read_text(encoding="utf-8")
        self.assertIn("Win32_Process", restore_ps1)
        self.assertIn("waitress-serve", restore_ps1)

    def test_restore_sh_commit_hash_regex_and_restart_handling(self) -> None:
        content = (ROOT / "restore.sh").read_text(encoding="utf-8")
        self.assertNotIn("awk -F'_' '{print $(NF-1)}'", content)
        self.assertIn(
            "^flashcards_[0-9]{8}_[0-9]{6}_([a-f0-9]{4,40})(_[a-zA-Z0-9]+)?(_update)?\\.db$",
            content,
        )
        self.assertIn('"$VENV_DIR/bin/pip" install -r requirements.txt', content)
        self.assertNotIn("sudo systemctl restart anki_pi)", content)

        pattern = re.compile(
            r"^flashcards_[0-9]{8}_[0-9]{6}_([a-f0-9]{4,40})(_[a-zA-Z0-9]+)?(_update)?\.db$"
        )
        match = pattern.match("flashcards_20260522_150953_d6a29c9_update.db")
        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(match.group(1), "d6a29c9")

        match_pid = pattern.match("flashcards_20260522_150953_d6a29c9_12345_update.db")
        self.assertIsNotNone(match_pid)
        assert match_pid is not None
        self.assertEqual(match_pid.group(1), "d6a29c9")

        match_no_suffix = pattern.match("flashcards_20260522_150953_abcd123.db")
        self.assertIsNotNone(match_no_suffix)
        assert match_no_suffix is not None
        self.assertEqual(match_no_suffix.group(1), "abcd123")

        self.assertIsNone(
            pattern.match("flashcards_before_restore_20261201_143513_12345.db")
        )
        self.assertIsNone(pattern.match("flashcards_before_restore_abcd1234.db"))
        self.assertIsNone(pattern.match("flashcards_20261201_143513_update.db"))

    def test_ci_pyproject_and_gitignore_hygiene(self) -> None:
        ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("pytest -v", ci)
        self.assertIn("bash -n install.sh update.sh restore.sh", ci)
        self.assertIn("CLI smoke test", ci)
        self.assertNotIn("python -m unittest discover", ci)

        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertNotIn("reproduce_20260908", pyproject)

        gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
        for entry in (".mypy_cache/", ".ruff_cache/", ".codegraph/", "backups/"):
            self.assertIn(entry, gitignore)


if __name__ == "__main__":
    unittest.main()
