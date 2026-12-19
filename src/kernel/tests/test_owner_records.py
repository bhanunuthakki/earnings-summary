"""Tenets: owner actions and evidence-grounded distillation over scored decisions."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import decisions, tenets
from kernel.store import KernelStore


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    yield kernel
    kernel.close()


def _detail(store: KernelStore, row_id: int) -> dict[str, Any]:
    return json.loads(store.journal(ids=[row_id])[0]["detail_json"] or "{}")


def _status(store: KernelStore, row_id: int) -> str:
    return str(store.journal(ids=[row_id])[0]["status"])


def test_tenets_supersede_distill_approve_revert(store: KernelStore) -> None:
    first = tenets.add(store, "Size up only after two prints confirm the turn")
    scope = _detail(store, first)["scope"]
    assert scope == "tenet:size-up-only-after-two-prints"
    second = tenets.add(store, "Size up after one confirming print", scope)
    assert (_status(store, first), store.journal(ids=[second])[0]["ref_id"]) == (
        "superseded",
        first,
    )
    d1 = decisions.record(
        store, ticker="ACME", action="sell", decided_on="2026-08-01", note="Sold winner early"
    )
    d2 = decisions.record(
        store, ticker="BETA", action="trim", decided_on="2026-08-15", note="Trimmed winner early"
    )

    def writer(prompt: str) -> str:
        assert "Kernel tenet distillation" in prompt and "Sold winner early" in prompt
        return json.dumps(
            [
                {
                    "tenet": "Let winners run",
                    "scope": "tenet:winners",
                    "because": "2 calls in Sells & Trims showed early exits.",
                    "sources": [d1, d2],
                },
                {
                    "tenet": "Hallucinated stat",
                    "because": "99.9% of trades lost money.",  # figure not in record -> refused
                    "sources": [d1, d2],
                },
                {
                    "tenet": "Made up source",
                    "because": "2 calls failed.",
                    "sources": [999],
                },
                {
                    "tenet": "Revise sizing",
                    "scope": scope,
                    "because": "2 calls in Sells & Trims need sizing discipline.",
                    "sources": [d1, d2],
                },
            ]
        )

    got = tenets.distill(store, writer, on="2026-11-29")
    assert got["status"] == "ok" and len(got["proposed"]) == 2 and got["refused"] == 2
    assert [r["id"] for r in tenets.rows(store)] == [second]
    assert tenets.distill(store, writer, on="2026-11-29")["status"] == "no_new_decisions"
    winners, sizing = got["proposed"]
    assert "2 calls" in _detail(store, winners)["because"]
    tenets.reject(store, winners)
    assert _status(store, winners) == "archived"
    tenets.approve(store, sizing)
    assert [r["id"] for r in tenets.rows(store)] == [sizing] and _status(
        store, second
    ) == "superseded"
    assert tenets.revert(store, sizing) == second
    assert [r["id"] for r in tenets.rows(store)] == [second]
    with pytest.raises(ValueError, match="not proposed"):
        tenets.approve(store, second)
    assert [t["tenet"] for t in tenets.anchor(store)] == ["Size up after one confirming print"]
