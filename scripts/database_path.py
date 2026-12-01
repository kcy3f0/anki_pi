"""Resolve the database exactly once for the app and maintenance commands."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv


def resolve_database_path(project_dir: Path | None = None) -> Path:
    root = project_dir or Path(__file__).resolve().parent.parent
    load_dotenv(root / ".env", override=False)
    raw_path = (os.environ.get("DATABASE_PATH") or "").strip() or "flashcards.db"
    path = Path(raw_path).expanduser()
    return (path if path.is_absolute() else root / path).resolve()


if __name__ == "__main__":
    print(resolve_database_path())
