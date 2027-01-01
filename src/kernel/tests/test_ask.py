"""The Ask set's pass rule."""

from __future__ import annotations

import json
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


def test_the_book_says_what_holdings_share_once_and_keeps_every_figure() -> None:
    def row(ident: int, value: float | None, **more: object) -> dict[str, object]:
        shared = {"unit": "x", "observed_on": "2026-11-30", "publisher": "kernel.valuation"}
        return {"cite": f"[s:{ident}]", "value": value} | shared | more

    formula = "price / consensus EPS"
    peers = [{"ticker": "PEER", "forward_pe": 12.345678, "cite": "[s:9]"}]
    given = {
        "as_of": "2026-11-30",
        "posture": {"top1_weight": row(7, 0.25)},
        "holdings": [
            {"ticker": "AAA", "zone": ("ordinary", "no concern"), "weight": row(1, 0.25),
             "valuation": {"forward_pe": row(2, 20.5, formula=formula),
                           "peer_median": row(3, 18.0, peers=peers)},
             "valuation_gaps": ["DCF: withheld"]},
            {"ticker": "BBB", "zone": ("ordinary", "no concern"), "weight": row(4, 0.125),
             "valuation": {"forward_pe": row(5, 30.0, formula=formula, review="stale")}},
            {"ticker": "CCC", "zone": ("starter", "small"),
             "weight": row(6, None, observed_on="2026-11-29", unavailable={"reason": "no_price"})},
        ],
    }  # fmt: skip
    short = ask.short_book(given)
    assert json.dumps(short).count(formula) == 1 and short["as_of"] == "2026-11-30"
    assert short["zones"] == {"ordinary": "no concern", "starter": "small"}
    assert [held["rows"] for held in short["holdings"]] == [
        [
            "weight 0.25 [s:1]",
            "forward_pe 20.5 [s:2]",
            "peer_median 18 [s:3], peers PEER 12.3457 [s:9]",
        ],
        ["weight 0.125 [s:4]", "forward_pe 30 [s:5], review stale"],
        ['weight unavailable [s:6], observed_on 2026-11-29, unavailable {"reason": "no_price"}'],
    ]
    assert short["posture"] == [
        "top1_weight 0.25 [s:7], unit x, observed_on 2026-11-30, publisher kernel.valuation"
    ]
    assert short["holdings"][0]["valuation_gaps"] == ["DCF: withheld"]
