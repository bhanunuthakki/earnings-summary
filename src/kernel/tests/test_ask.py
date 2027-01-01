"""The Ask set's pass rule."""

from __future__ import annotations

from typing import cast

import pytest

from kernel import ask
from kernel.store import KernelStore


def _answer(status: str, body: str, citations: int = 0) -> ask.Answer:
    cites: list[dict[str, object]] = [{"cite": "[f:1]"}] * citations
    return ask.Answer("ACME", "q", status, body, citations=cites)


def test_score_values_verdicts_cites_and_refusals() -> None:
    assert ask.score(
        _answer("answered", "Revenue was $1.2 billion [f:1].", 1), {"values": [1.2e9]}
    )[0]
    assert not ask.score(
        _answer("answered", "Revenue was $1.3 billion [f:1].", 1), {"values": [1.2e9]}
    )[0]
    assert ask.score(
        _answer("answered", "The case is pressured [t:case]."), {"verdict": "pressured"}
    )[0]
    assert ask.score(_answer("answered", "No cite at all."), {})[1] == "no cite"
    assert ask.score(_answer("no_evidence", "Not in the evidence: no price."), {"refuse": True})[0]
    assert not ask.score(_answer("refused", "x"), {"refuse": True})[0]


def test_the_prompt_keeps_all_that_was_said_and_only_the_tables_asked_about(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    said = "Services are near peak run rate in Q4 2026 and will taper toward 2029, the CFO said."
    table = "Revenue 64,102 59,774 56,189 12.4% 11.9% Margin 41.2% 39.8% 38.1% 2026 2025 2024"
    given = [
        {"cite": f"[p:{n}]", "text": text}
        for n, text in enumerate([said, table, table, table * 200])
    ]
    monkeypatch.setattr(ask, "TABLE_CHARS", len(table))

    class Store:
        def search_issuer_passages(self, *_: object, **__: object) -> list[dict[str, int]]:
            return [{"id": 3}, {"id": 2}, {"id": 1}]

    def trimmed(question: str) -> list[str]:
        got = ask._trimmed(cast(KernelStore, Store()), given, question, 1, "2026-09-30")  # pyright: ignore[reportPrivateUsage]
        return [str(row["cite"]) for row in got]

    assert trimmed("operating margin") == ["[p:0]", "[p:2]"]  # the best table that fits
    assert trimmed("") == ["[p:0]"]  # nothing to match: still all that was said
