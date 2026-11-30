"""Call-only KPIs: a figure is stored only when its words are in the cited passage."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import call_kpis, facts, loop, sweep, valuation
from kernel.store import KernelStore

SAID = "We continue to see a subscription net retention rate of over 121% this quarter."
ASKED = "What was the net retention rate on the large accounts, roughly 130%?"
SPEC = {
    "ACME": [
        {"metric": "kpi:ACME:subscription_nrr", "label": "Subscription net retention rate",
         "unit": "percent", "terms": ["retention"], "ask": "the subscription NRR, in percent"}
    ]
}  # fmt: skip

PROTECTED = loop.protected


def _never(now: dt.datetime) -> bool:
    return False


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[KernelStore]:
    spec = tmp_path / "call_kpis.json"
    spec.write_text(json.dumps(SPEC), encoding="utf-8")
    monkeypatch.setattr(call_kpis, "SPECS", spec)
    monkeypatch.setattr(loop, "protected", _never)  # any clock time
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.begin()
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    kernel.insert_rows(
        "documents",
        [
            {"id": 1, "issuer_id": 1, "kind": "earnings_call_transcript", "source": "aggregator:x",
             "period_end": "2026-09-30"},
            {"id": 2, "issuer_id": 1, "kind": "earnings_call_transcript", "source": "issuer",
             "period_end": "2026-09-30"},
        ],
    )  # fmt: skip
    turns = [
        (1, "Jane Roe", '{"speaker_role": "management"}', SAID),
        (2, "Jane Roe", '{"speaker_role": "management"}', SAID),
        (3, "Al Analyst", '{"speaker_role": "analyst"}', ASKED),
        (4, "Jane Roe", '{"speaker_role": "management"}', "Revenue grew 9%."),
    ]
    kernel.insert_rows(
        "passages",
        [
            {"id": pid, "document_id": 1 if pid == 1 else 2, "kind": "transcript_turn",
             "speaker": who, "locator_json": where, "text": text}
            for pid, who, where, text in turns
        ],
    )  # fmt: skip
    kernel.commit()
    yield kernel
    kernel.close()


def test_a_grounded_call_figure_is_stored_once_with_its_quote(store: KernelStore) -> None:
    asked: list[str] = []
    answer = [
        {"metric": "kpi:ACME:subscription_nrr", "passage_id": 3, "quote": ASKED,
         "value_text": "roughly 130%", "value": 130, "kind": "management_claim"},
        {"metric": "kpi:ACME:subscription_nrr", "passage_id": 2, "quote": "over 121% this year",
         "value_text": "over 121%", "value": 121, "kind": "management_claim"},
        {"metric": "kpi:ACME:subscription_nrr", "passage_id": 2, "quote": SAID,
         "value_text": "over 121%", "value": 112, "kind": "management_claim"},
        {"metric": "kpi:ACME:subscription_nrr", "passage_id": 2,
         "quote": "a subscription net retention rate of over 121%", "value_text": "over 121%",
         "value": 121, "kind": "management_claim"},
    ]  # fmt: skip

    def writer(prompt: str) -> str:
        asked.append(prompt)
        return json.dumps(answer)

    done = call_kpis.run(store, "ACME", writer, model="test")
    assert [d["status"] for d in done] == ["extracted"]  # one transcript per quarter: the issuer's
    assert done[0]["document_id"] == 2 and done[0]["admitted"] == 1
    assert done[0]["rejected"] == {
        "analyst_words": 1,
        "quote_not_in_passage": 1,
        "value_text_disagrees": 1,
    }
    assert "Revenue grew" not in asked[0]  # only the turns that name the KPI are sent
    (fact,) = facts.get(store, "ACME", ["kpi:ACME:subscription_nrr"]).facts
    assert (fact.value, fact.kind, fact.speaker, fact.period_type) == (
        121.0, "management_claim", "Jane Roe", "Q3",
    )  # fmt: skip
    assert fact.excerpt == "a subscription net retention rate of over 121%"
    again = call_kpis.run(store, "ACME", writer, model="test")
    assert [d["status"] for d in again] == ["reused"] and len(asked) == 1


def test_a_transcript_without_the_kpi_terms_costs_no_call(store: KernelStore) -> None:
    def writer(prompt: str) -> str:
        raise AssertionError("no call expected")

    SPEC["ACME"][0]["terms"] = ["backlog"]
    try:
        call_kpis.SPECS.write_text(json.dumps(SPEC), encoding="utf-8")
        assert [d["status"] for d in call_kpis.run(store, "ACME", writer, model=None)] == [
            "no_passage"
        ]
    finally:
        SPEC["ACME"][0]["terms"] = ["retention"]


def _only_acme(store: KernelStore, root: Path) -> list[str]:
    return ["ACME"]


def _nothing(*args: object, **kwargs: object) -> dict[str, Any]:
    return {}


def _none(*args: object, **kwargs: object) -> list[Any]:
    return []


def test_the_loop_reads_each_new_transcript_once_outside_the_protected_windows(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each pass reads only transcripts not yet read; a protected window defers the call."""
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
            now=lambda: at, kpi_writer=writer, root=tmp_path,
        )  # fmt: skip

    early = run(dt.datetime(2026, 11, 30, 4, 30))  # the morning pipeline window
    assert early["call_kpis"]["ACME"][0]["status"] == "protected_window" and calls == []
    later = run(dt.datetime(2026, 11, 30, 9, 20))
    assert later["call_kpis"]["ACME"][0]["status"] == "extracted" and calls == ["ACME"]
    assert run(dt.datetime(2026, 11, 30, 13, 20))["call_kpis"]["ACME"] == []  # read already
    assert calls == ["ACME"]
