# adapters/sql_helpers.py
from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Any, TypeVar

T = TypeVar("T")

SQLITE_IN_CHUNK_SIZE = 500

EXAM_DECKS_SUBQUERY = """
SELECT deck_id FROM exam_decks WHERE exam_id = ?
UNION
SELECT deck_id FROM deck_folders WHERE folder_id IN (
    SELECT folder_id FROM exam_folders WHERE exam_id = ?
)
"""


def chunked(
    items: Sequence[T], size: int = SQLITE_IN_CHUNK_SIZE
) -> Iterator[Sequence[T]]:
    """Yield slices of at most `size` items to stay within SQLite variable limits."""
    for idx in range(0, len(items), size):
        yield items[idx : idx + size]


def escape_like(text: str) -> str:
    """Escape SQL LIKE wildcard characters using backslash."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def fetch_card_decks(
    conn: Any, card_ids: Sequence[int]
) -> tuple[dict[int, list[str]], dict[int, list[int]]]:
    """Fetch deck names and IDs for the given card IDs in a single JOIN per chunk."""
    deck_names_map: dict[int, list[str]] = {}
    deck_ids_map: dict[int, list[int]] = {}
    if not card_ids:
        return deck_names_map, deck_ids_map

    for batch in chunked(list(card_ids)):
        placeholders = ",".join("?" for _ in batch)
        # Placeholders contains only "?" tokens.
        rows = conn.execute(
            f"""
            SELECT cd.card_id, d.id AS deck_id, d.name
            FROM card_decks cd
            JOIN decks d ON d.id = cd.deck_id
            WHERE cd.card_id IN ({placeholders})
            ORDER BY d.id
            """,  # nosec B608
            tuple(batch),
        ).fetchall()
        for row in rows:
            cid = row["card_id"]
            deck_names_map.setdefault(cid, []).append(row["name"])
            deck_ids_map.setdefault(cid, []).append(row["deck_id"])

    return deck_names_map, deck_ids_map
