"""The Ask set's pass rule."""

from __future__ import annotations

from kernel import ask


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
