"""Create or validate a consistent SQLite backup, including WAL contents."""

from __future__ import annotations

import argparse
import sqlite3
import time
from contextlib import closing
from pathlib import Path


def backup_database(source: Path, destination: Path, timeout: float = 10.0) -> None:
    source = source.resolve()
    destination = destination.resolve()
    if not source.is_file():
        raise FileNotFoundError(source)
    if source == destination or (destination.exists() and source.samefile(destination)):
        raise ValueError("Source and destination must be different databases")
    destination.parent.mkdir(parents=True, exist_ok=True)

    deadline = time.monotonic() + timeout

    def progress(status, remaining, total):
        if status != sqlite3.SQLITE_DONE and time.monotonic() > deadline:
            raise TimeoutError("SQLite backup timed out; close other writers and retry")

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


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    backup_database(args.source, args.destination)


if __name__ == "__main__":
    main()
