"""Resolve the database exactly once for the app and maintenance commands."""

import os
from pathlib import Path

from dotenv import load_dotenv


def resolve_database_path(project_dir: Path | None = None) -> Path:
    root = project_dir or Path(__file__).resolve().parent.parent
    load_dotenv(root / ".env", override=False)
    path = Path(os.environ.get("DATABASE_PATH") or "flashcards.db").expanduser()
    return (path if path.is_absolute() else root / path).resolve()


if __name__ == "__main__":
    print(resolve_database_path())
