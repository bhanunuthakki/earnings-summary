"""``passages.*``: source text with speaker and locator, searchable through FTS5."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass

from kernel.store import KernelStore

_TOKEN = re.compile(r"[\w$%.'-]+", re.UNICODE)


@dataclass(frozen=True)
class Passage:
    passage_id: int
    document_id: int
    kind: str
    speaker: str | None
    speaker_role: str | None
    seq: int | None
    current: bool | None
    text: str
    speaker_title: str | None = None

    @property
    def cite(self) -> str:
        return f"[p:{self.passage_id}]"


def _passage(row: sqlite3.Row) -> Passage:
    locator = json.loads(row["locator_json"] or "{}")
    seq = locator.get("seq")
    current = locator.get("current")
    return Passage(
        passage_id=int(row["id"]),
        document_id=int(row["document_id"]),
        kind=str(row["kind"]),
        speaker=row["speaker"],
        speaker_role=locator.get("speaker_role"),
        seq=int(seq) if isinstance(seq, int) else None,
        current=current if isinstance(current, bool) else None,
        text=str(row["text"]),
        speaker_title=locator.get("speaker_title"),
    )


def match_expression(query: str, *, any_term: bool = False) -> str | None:
    """Quote every token, so user text can never inject FTS5 syntax. Tokens are ANDed,
    or ORed with ``any_term`` (a question's words rank passages rather than filter them)."""
    tokens = _TOKEN.findall(query)
    if not tokens:
        return None
    joiner = " OR " if any_term else " "
    return joiner.join('"' + token.replace('"', '""') + '"' for token in tokens)


def search(
    store: KernelStore,
    query: str,
    *,
    ticker: str | None = None,
    limit: int = 20,
    any_term: bool = False,
    decks: bool | None = None,
) -> list[Passage]:
    """Search passages. ``decks`` keeps only slide-deck passages, or none of them."""
    expression = match_expression(query, any_term=any_term)
    if expression is None:
        return []
    issuer_id = store.issuer_id(ticker) if ticker else None
    if ticker and issuer_id is None:
        return []
    return [
        _passage(row)
        for row in store.search_passages(expression, issuer_id=issuer_id, limit=limit, decks=decks)
    ]


def get(store: KernelStore, ids: Sequence[int]) -> list[Passage]:
    return [_passage(row) for row in store.passages(ids=ids)]


def document(store: KernelStore, document_id: int) -> list[Passage]:
    """Every passage of one document, in source order."""
    return sorted(
        (_passage(row) for row in store.passages(document_id=document_id)),
        key=lambda passage: passage.seq if passage.seq is not None else passage.passage_id,
    )
