"""Thesis figures read from source text: stored only when their words are in the cited passage."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import call_kpis, facts, loop, sweep, thesis, valuation
from kernel.store import KernelStore

NRR = "kpi:ACME:subscription_net_retention_rate"
SAID = "We continue to see a subscription net retention rate of over 121% this quarter."
ASKED = "What was the subscription net retention rate on large accounts, roughly 130%?"
RELEASE = (
    "Revenue for the third quarter of 2026 was $1,234.5 million, compared with $1,100.0 million "
    "in the third quarter of 2025. Gross profit for the third quarter was $800.0 million."
)
RULES = [
    {"rule_id": "acme_nrr", "kpi_name": "Subscription net retention rate", "comparator": "lt",
     "threshold": 110, "unit": "percent"},
    {"rule_id": "acme_gm", "kpi_name": "Gross Margin (GAAP)", "comparator": "lt",
     "threshold": 40, "unit": "percent"},
]  # fmt: skip
PROTECTED = loop.protected


def _never(now: dt.datetime) -> bool:
    return False


def _revenue(end: str, value: float, kind: str) -> dict[str, Any]:
    return {"issuer_id": 1, "metric_key": "fin:revenue", "period_end": end, "period_type": kind,
            "dims_json": "{}", "value": value, "unit": "USD", "currency": "USD",
            "raw_value_text": f"{value / 1e6:,.1f}", "kind": "reported", "document_id": 2,
            "extractor": "kernel.extract.release_table", "status": "admitted"}  # fmt: skip


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "holdings"
    folder.mkdir()
    (folder / "ACME.json").write_text(json.dumps({"break_rules": RULES}), encoding="utf-8")
    return folder


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[KernelStore]:
    monkeypatch.setattr(loop, "protected", _never)  # any clock time
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.begin()
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    kernel.insert_rows(
        "metrics",
        [{"key": k, "family": "financial", "label": k[4:]} for k in ("fin:revenue", "fin:gross_profit")],
    )  # fmt: skip
    kernel.insert_rows(
        "documents",
        [
            {"id": 1, "issuer_id": 1, "kind": "earnings_call_transcript", "source": "issuer",
             "period_end": "2026-09-30"},
            {"id": 2, "issuer_id": 1, "kind": "sec_earnings_filing", "source": "sec_edgar",
             "period_end": "2026-09-30"},
            {"id": 3, "issuer_id": 1, "kind": "legacy:llm_summary", "source": "legacy",
             "period_end": "2026-09-30"},
        ],
    )  # fmt: skip
    turns = [
        (1, 1, "Jane Roe", "management", SAID),
        (2, 1, "Al Analyst", "analyst", ASKED),
        (3, 2, None, None, RELEASE),
        (4, 3, None, None, "Backlog grew to $9 billion in the third quarter."),
    ]
    kernel.insert_rows(
        "passages",
        [
            {"id": pid, "document_id": doc, "kind": "transcript_turn", "speaker": who,
             "locator_json": json.dumps({"speaker_role": role}), "text": text}
            for pid, doc, who, role, text in turns
        ],
    )  # fmt: skip
    kernel.insert_rows(
        "facts",
        [_revenue("2026-09-30", 1234.5e6, "Q3"), _revenue("2025-09-30", 1100.0e6, "Q3")],
    )
    kernel.commit()
    yield kernel
    kernel.close()


def _owner(root: Path) -> thesis.Thesis:
    owner = thesis.get("ACME", root)
    assert owner is not None
    return owner


def test_the_asks_come_from_the_thesis_rules(store: KernelStore, root: Path) -> None:
    """A rule with no metric gets one named after it; a formula rule asks for its missing
    input in the issuer's reporting currency; a stored input is not asked."""
    want = call_kpis.wanted(store, "ACME", 1, "2026-09-30", _owner(root))
    assert {s["metric"]: (s["label"], s["unit"], s["terms"]) for s in want} == {
        NRR: ("Subscription net retention rate", "percent", ["subscription net retention rate"]),
        "fin:gross_profit": ("gross profit", "USD", ["gross profit"]),
    }


def test_one_call_per_quarter_admits_only_grounded_figures(store: KernelStore, root: Path) -> None:
    asked: list[str] = []
    gross = {"metric": "fin:gross_profit", "passage_id": 3, "value_text": "$800.0 million",
             "value": 800.0, "period_text": "third quarter", "unit": "amount",
             "scale": "millions", "currency": "USD", "kind": "reported",
             "quote": "Gross profit for the third quarter was $800.0 million"}  # fmt: skip
    nrr = {"metric": NRR, "passage_id": 1, "quote": "a subscription net retention rate of over 121%",
           "value_text": "over 121%", "value": 121, "period_text": "this quarter",
           "unit": "percent", "kind": "management_claim"}  # fmt: skip
    answer = [
        {**nrr, "passage_id": 2, "quote": "roughly 130%", "value_text": "roughly 130%", "value": 130},
        {**gross, "quote": "Gross profit was $900.0 million"},
        {**gross, "quote": "compared with $1,100.0 million in the third quarter of 2025",
         "value_text": "$1,100.0 million", "value": 1100.0, "period_text": "third quarter of 2025"},
        {**gross, "quote": "$1,100.0 million in the third quarter of 2025",
         "value_text": "$1,100.0 million", "value": 1100.0},  # the year-earlier figure
        {**gross, "currency": "EUR"},
        {**nrr, "value": 112},
        gross,
        nrr,
    ]  # fmt: skip

    def writer(prompt: str) -> str:
        asked.append(prompt)
        return json.dumps(answer)

    (done,) = call_kpis.run(store, "ACME", writer, model="test", root=root)
    assert len(asked) == 1 and done["status"] == "extracted" and done["admitted"] == 2
    assert done["rejected"] == {
        "analyst_words": 1,
        "quote_not_in_passage": 1,
        "comparison_figure": 1,
        "period_not_this_quarter": 1,
        "unit_disagrees": 1,
        "value_text_disagrees": 1,
    }
    assert "Backlog" not in asked[0]  # a model summary is never a source
    (profit,) = facts.get(store, "ACME", ["fin:gross_profit"]).facts
    assert (profit.value, profit.unit, profit.currency, profit.scale, profit.period_type) == (
        800e6, "USD", "USD", "1e+06", "Q3",
    )  # fmt: skip
    (rate,) = facts.get(store, "ACME", [NRR]).facts
    assert (rate.value, rate.kind, rate.speaker, rate.excerpt) == (
        121.0, "management_claim", "Jane Roe", nrr["quote"],
    )  # fmt: skip
    verdicts = {v.rule_id: v for v in thesis.check(store, "ACME", "2026-09-30", _owner(root))}
    assert (verdicts["acme_nrr"].status, verdicts["acme_gm"].status) == ("met", "met")
    again = call_kpis.run(store, "ACME", writer, model="test", root=root)
    assert [d["status"] for d in again] == ["nothing_unfilled"] and len(asked) == 1


def test_a_stored_value_is_not_asked_and_a_read_quarter_is_not_sent_again(
    store: KernelStore, root: Path
) -> None:
    store.begin()
    store.insert_rows(
        "facts", [{**_revenue("2026-09-30", 800e6, "Q3"), "metric_key": "fin:gross_profit"}]
    )
    store.commit()  # fmt: skip
    asked: list[str] = []

    def writer(prompt: str) -> str:
        asked.append(prompt)
        return "[]"

    (done,) = call_kpis.run(store, "ACME", writer, model="test", root=root)
    assert done["metrics"] == [NRR] and "fin:gross_profit" not in asked[0]
    assert [d["status"] for d in call_kpis.run(store, "ACME", writer, model=None, root=root)] == [
        "reused"
    ]
    assert len(asked) == 1


def test_a_quarter_with_no_candidate_passage_costs_no_call(store: KernelStore, root: Path) -> None:
    (root / "ACME.json").write_text(
        json.dumps({"break_rules": [{**RULES[0], "kpi_name": "Backlog"}]}), encoding="utf-8"
    )

    def writer(prompt: str) -> str:
        raise AssertionError("no call expected")

    (done,) = call_kpis.run(store, "ACME", writer, model=None, root=root)
    assert (done["status"], done["unasked"]) == ("no_passage", ["kpi:ACME:backlog"])


@pytest.mark.parametrize(
    ("words", "fye", "end", "named"),
    [
        ("third quarter", 12, "2026-09-30", True),
        ("Three Months Ended September 30, 2026", 12, "2026-09-30", True),
        ("this quarter", 12, "2026-09-30", True),
        ("3Q26", 12, "2026-09-30", True),
        ("third quarter of 2025", 12, "2026-09-30", False),  # a year-earlier figure
        ("Nine Months Ended September 30, 2026", 12, "2026-09-30", False),
        ("fourth quarter", 12, "2026-09-30", False),  # guidance or another quarter
        ("June 30, 2026", 12, "2026-09-30", False),
        ("2026", 12, "2026-09-30", False),  # no quarter named
        ("third quarter of fiscal 2027", 1, "2026-10-31", True),
        ("Q3 FY27", 1, "2026-10-31", True),
        ("Q3 FY26", 1, "2026-10-31", False),
    ],
)
def test_the_period_words_must_name_the_quarter(
    words: str, fye: int, end: str, named: bool
) -> None:
    quarter = call_kpis.Quarter.of(end, fye)
    assert quarter is not None and quarter.named_by(words) is named


def _only_acme(store: KernelStore, root: Path) -> list[str]:
    return ["ACME"]


def _nothing(*args: object, **kwargs: object) -> dict[str, Any]:
    return {}


def _none(*args: object, **kwargs: object) -> list[Any]:
    return []


def test_the_loop_reads_the_newest_quarter_once_outside_the_protected_windows(
    store: KernelStore, root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(loop, "protected", PROTECTED)
    monkeypatch.setattr(loop, "covered", _only_acme)
    monkeypatch.setattr(loop, "acquire_issuer", _nothing)
    monkeypatch.setattr(valuation, "sync_market", _none)
    monkeypatch.setattr(sweep, "run", _nothing)
    calls: list[str] = []

    def writer(prompt: str, ticker: str) -> str:
        calls.append(ticker)
        return "[]"

    def run(at: dt.datetime) -> dict[str, Any]:
        return loop.run_once(
            store, tmp_path / "k.db", since="2026-06-30", writer=None, model=None,
            now=lambda: at, kpi_writer=writer, root=root,
        )  # fmt: skip

    early = run(dt.datetime(2026, 11, 30, 4, 30))  # the morning pipeline window
    assert early["call_kpis"]["ACME"][0]["status"] == "protected_window" and calls == []
    later = run(dt.datetime(2026, 11, 30, 9, 20))
    assert later["call_kpis"]["ACME"][0]["status"] == "extracted" and calls == ["ACME"]
    assert run(dt.datetime(2026, 11, 30, 13, 20))["call_kpis"]["ACME"] == []  # read already
    assert calls == ["ACME"]
