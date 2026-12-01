"""Create or validate a consistent SQLite backup, including WAL contents."""

from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path


def backup_database(source: Path, destination: Path, timeout: float = 10.0) -> None:
    if timeout <= 0:
        raise ValueError("Timeout must be positive")
    source = Path(source).resolve()
    destination = Path(destination).resolve()
    if not source.is_file():
        raise FileNotFoundError(f"Source database not found: {source}")
    if destination.exists() and destination.is_dir():
        raise ValueError(f"Destination must be a file, not a directory: {destination}")
    if source == destination or (destination.exists() and source.samefile(destination)):
        raise ValueError("Source and destination must be different databases")
    destination.parent.mkdir(parents=True, exist_ok=True)

    deadline = time.monotonic() + timeout
    created_destination = not destination.exists()

    def progress(status: int, remaining: int, total: int) -> None:
        if status != sqlite3.SQLITE_DONE and time.monotonic() > deadline:
            raise TimeoutError("SQLite backup timed out; close other writers and retry")

    try:
        with (
            closing(
                sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=timeout)
            ) as src,
            closing(sqlite3.connect(destination, timeout=timeout)) as dst,
        ):
            with dst:
                src.backup(dst, pages=256, progress=progress, sleep=0.05)
                result = dst.execute("PRAGMA integrity_check").fetchone()
                if not result or result[0] != "ok":
                    raise RuntimeError(f"Backup integrity check failed: {result!r}")
    except Exception:
        if created_destination and destination.exists():
            try:
                destination.unlink()
            except OSError:
                pass
        raise


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--timeout", type=float, default=10.0)
    args = parser.parse_args(argv)
    try:
        backup_database(args.source, args.destination, timeout=args.timeout)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(f"Backup failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
