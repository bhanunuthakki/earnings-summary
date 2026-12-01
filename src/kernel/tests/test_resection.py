"""A kept report split by an older section parser is split again; readers see the newest
split, old passages still resolve by id. Synthetic issuer and text only."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from kernel import acquire, extract
from kernel.store import KernelStore

FILLER = "Words of the business section that run on and on. " * 10
HTML = (
    "<p>Part I</p><p>Item 1. Business 3</p><p>Item 7. Other 9</p>"
    f"<p>PART I</p><p>I tem 1. Business</p><p>{FILLER}</p>"
    f"<p>P art II</p><p>I tem 7. Other</p><p>{FILLER} zephyrine</p>"
).encode()


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    yield kernel
    kernel.close()


def _report(store: KernelStore, old: list[tuple[str, str]]) -> int:
    """A kept annual report with section passages an older parser labelled ``old``."""
    store.begin()
    got = acquire.store_bytes(
        store, ticker="AAA", source="sec_edgar", kind="sec_annual_report",
        url="https://example.test/a", content=HTML, period_end="2026-06-30",
    )  # fmt: skip
    for part, item in old:
        locator = {"part": part, "item": item, "extractor": f"{extract.SECTION_EXTRACTOR}@2"}
        store.insert_one(
            "passages",
            {
                "document_id": got.document_id,
                "kind": "filing_section",
                "locator_json": json.dumps(locator),
                "text": f"{FILLER} zephyrine",
            },
        )
    store.index_passages(got.document_id)
    store.commit()
    assert got.document_id is not None
    return got.document_id


def _places(store: KernelStore, document_id: int) -> set[tuple[str, str]]:
    return {
        (json.loads(r["locator_json"]).get("part", ""), json.loads(r["locator_json"])["item"])
        for r in store.passages(document_id=document_id)
    }


def test_an_older_split_is_superseded_and_old_ids_still_resolve(store: KernelStore) -> None:
    document_id = _report(store, [("", "cover"), ("I", "1")])  # the old parser lost Item 7
    old_ids = [int(r["id"]) for r in store.passages(document_id=document_id)]
    assert extract.resection_issuer(store, 1, since="2026-07-01") == 0  # outside the window
    added = extract.resection_issuer(store, 1, since="2025-01-01")
    assert added > 0
    assert _places(store, document_id) == {("I", "1"), ("II", "7")}
    current = store.passages(document_id=document_id)
    assert all(json.loads(r["locator_json"])["extractor"].endswith("@3") for r in current)
    assert [int(r["id"]) for r in store.passages(ids=old_ids)] == old_ids
    hits = store.search_passages("zephyrine")
    assert len(hits) == 1 and int(hits[0]["id"]) not in old_ids
    assert extract.resection(store, document_id) == 0  # a second run adds nothing


def test_an_unchanged_split_adds_no_text(store: KernelStore) -> None:
    document_id = _report(store, [("I", "1"), ("II", "7")])
    before = store.passages(document_id=document_id)
    assert extract.resection(store, document_id) == 0
    assert store.passages(document_id=document_id) == before
