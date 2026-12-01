"""``review.*``: open questions an agent puts to the owner, and the owner's answers.

``kernel review add`` asks; the owner answers on ``/review`` (or ``kernel review answer``). The
answer is recorded for the agent that asked; nothing runs. Questions are ``settings`` rows keyed
``review:questions:<ref>``, the keys the K8 review used, so a question asked before K9 keeps its
row; a keep or discard mark from that review reads as its answer. No table is added.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sys
from pathlib import Path
from typing import Any, cast

from kernel.store import KernelStore

PREFIX = "review:questions:"


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def _write(store: KernelStore, key: str, item: dict[str, Any], *, replace: bool) -> None:
    own = not store.in_transaction
    if own:
        store.begin()
    store.put_setting(key, json.dumps(item, sort_keys=True), replace=replace)
    if own:
        store.commit()


def questions(store: KernelStore) -> list[dict[str, Any]]:
    """Every question, open ones first, then by date and key; ``answer`` is None while open."""
    found: list[dict[str, Any]] = []
    for row in store.settings(PREFIX):
        item = cast(dict[str, Any], json.loads(row["value_json"]))
        answer = item.get("answer") or item.get("mark")
        found.append(item | {"key": str(row["key"]), "answer": answer})
    return sorted(found, key=lambda q: (q["answer"] is not None, str(q.get("date")), q["key"]))


def add(
    store: KernelStore,
    title: str,
    summary: str = "",
    *,
    link: str | None = None,
    ref: str | None = None,
) -> str:
    """Ask the owner a question; return its key. The same ``ref`` twice is one question."""
    if not title.strip():
        raise ValueError("a question needs a title")
    if link and not (link.startswith("/") or link.startswith("https://")):
        raise ValueError("a link is a reader path (/c/...) or an https address")
    slug = re.sub(r"[^a-z0-9]+", "-", (ref or title).lower()).strip("-")[:60] or "question"
    item = {"category": "questions", "ref": slug, "title": title.strip()}
    item |= {"summary": summary.strip(), "link": link, "date": _now()[:10], "created_at": _now()}
    _write(store, PREFIX + slug, item, replace=False)
    return PREFIX + slug


def answer(store: KernelStore, key: str, text: str) -> dict[str, Any]:
    """Record the owner's answer (a later answer replaces it); return the question."""
    if not text.strip():
        raise ValueError("an answer needs text")
    rows = {str(r["key"]): str(r["value_json"]) for r in store.settings(PREFIX)}
    if key not in rows:
        raise ValueError(f"no question {key!r}")
    item = cast(dict[str, Any], json.loads(rows[key]))
    item |= {"answer": text.strip(), "answered_at": _now()}
    _write(store, key, item, replace=True)
    return item | {"key": key}


def register(commands: Any) -> None:
    """Add ``review`` to ``kernel``'s parser (``commands`` is its subparsers action)."""
    review = commands.add_parser("review", help="open questions for the owner and the answers")
    review.add_argument("verb", choices=["add", "list", "answer"])
    review.add_argument("--db", type=Path, required=True)
    review.add_argument("--title", default="", help="add: the question")
    review.add_argument("--summary", default="", help="add: what the owner needs to decide")
    review.add_argument("--link", help="add: a reader path or https address")
    review.add_argument("--ref", help="add: a stable id, so a second add is the same question")
    review.add_argument("--key", default="", help="answer: the question's key")
    review.add_argument("--text", default="", help="answer: the owner's answer")


def run(args: Any) -> int:
    store = KernelStore.open(args.db)
    try:
        if args.verb == "add":
            key = add(store, args.title, args.summary, link=args.link, ref=args.ref)
            out: object = {"key": key}
        elif args.verb == "answer":
            out = answer(store, args.key, args.text)
        else:
            found = questions(store)
            out = {"open": sum(q["answer"] is None for q in found), "questions": found}
    except ValueError as error:
        print(f"kernel: refused: {error}", file=sys.stderr)
        return 4
    finally:
        store.close()
    print(json.dumps(out, indent=2, default=str))
    return 0
