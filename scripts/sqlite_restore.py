"""Restore through SQLite's transactional backup API, never by replacing files."""

from __future__ import annotations

import argparse
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

if __package__:
    from .sqlite_backup import backup_database
else:
    from sqlite_backup import backup_database as _backup_database

    backup_database = _backup_database


def restore_database(
    source: Path, destination: Path, safety_backup: Path, timeout: float = 10.0
) -> None:
    if timeout <= 0:
        raise ValueError("Timeout must be positive")
    source, destination, safety_backup = (
        Path(path).resolve() for path in (source, destination, safety_backup)
    )
    paths = (source, destination, safety_backup)
    if len(set(paths)) != 3 or any(
        a.exists() and b.exists() and a.samefile(b)
        for i, a in enumerate(paths)
        for b in paths[i + 1 :]
    ):
        raise ValueError("Backup, database and safety backup must have distinct paths")
    if safety_backup.exists():
        raise FileExistsError("Safety backup already exists; choose a new path")
    if destination.exists() and destination.is_dir():
        raise ValueError(f"Destination must be a file, not a directory: {destination}")
    if not source.is_file():
        raise FileNotFoundError(f"Backup file not found: {source}")
    # Validate an independent snapshot before touching the destination. Reading
    # via SQLite includes committed WAL content and rejects corrupt sources.
    with tempfile.TemporaryDirectory(prefix="anki_restore_") as temporary:
        validated = Path(temporary) / "validated.db"
        backup_database(source, validated, timeout)
        with closing(sqlite3.connect(validated)) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if not {"cards", "decks", "folders", "settings"}.issubset(tables):
                raise ValueError("Selected file is not an Anki Pi database")
        created_safety = False
        if destination.exists():
            backup_database(destination, safety_backup, timeout)
            created_safety = True
        # SQLite owns the write transaction and WAL lifecycle. A busy writer
        # causes a bounded failure; no manual WAL removal or file overwrite.
        try:
            backup_database(validated, destination, timeout, atomic_replace=False)
        except Exception:
            if created_safety and safety_backup.exists():
                try:
                    safety_backup.unlink()
                except OSError:
                    pass
            raise


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("safety_backup", type=Path)
    parser.add_argument("--timeout", type=float, default=10.0)
    args = parser.parse_args(argv)
    try:
        restore_database(
            args.source, args.destination, args.safety_backup, timeout=args.timeout
        )
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(f"Restore failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
