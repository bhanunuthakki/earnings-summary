"""Call-only KPIs: a figure is stored only when its words are in the cited passage."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import call_kpis, facts, llm, loop, sweep, valuation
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


GOOD = json.dumps(
    [
        {"metric": "kpi:ACME:subscription_nrr", "passage_id": 2, "quote": SAID,
         "value_text": "over 121%", "value": 121, "kind": "management_claim"}
    ]
)  # fmt: skip


@pytest.mark.parametrize("broken", ["I cannot help with that.", GOOD[:-20], ""])
def test_an_unreadable_answer_is_asked_again_and_never_read_as_no_figure(
    store: KernelStore, broken: str
) -> None:
    with pytest.raises(llm.LLMError, match="bad_output"):
        call_kpis.parse(broken)
    answers = [broken, GOOD]

    def writer(_: str) -> str:
        return answers.pop(0)

    (first,) = call_kpis.run(store, "ACME", writer, model="test")
    assert first["status"] == "parse_failed" and first["answer"] == broken[:500]
    assert "admitted" not in first
    assert [r["status"] for r in store.runs(call_kpis.JOB)] == ["parse_failed"]
    (again,) = call_kpis.run(store, "ACME", writer, model="test")
    assert (again["status"], again["admitted"]) == ("extracted", 1)
    (reused,) = call_kpis.run(store, "ACME", writer, model="test")
    assert reused["status"] == "reused" and not answers


def test_a_stuck_answer_stops_after_three_tries_and_a_true_empty_one_after_one(
    store: KernelStore,
) -> None:
    calls: list[str] = []

    def stuck(prompt: str) -> str:
        calls.append(prompt)
        return "no array"

    statuses = [call_kpis.run(store, "ACME", stuck, model=None)[0]["status"] for _ in range(5)]
    assert statuses == ["parse_failed"] * 3 + ["parse_failed_unchanged"] * 2 and len(calls) == 3
    store.conn.execute("DELETE FROM runs")
    store.commit()
    empty = [call_kpis.run(store, "ACME", lambda _: "[]", model=None)[0] for _ in range(2)]
    assert [d["status"] for d in empty] == ["extracted", "reused"]


def test_an_old_ok_run_that_may_hide_an_unreadable_answer_is_asked_once_more(
    store: KernelStore,
) -> None:
    """NOW, 2026-12-02: the lenient parser recorded any unreadable answer as ``ok``, 0 returned."""
    old = {"document_id": 2, "prompt": call_kpis.PROMPT_VERSION, "returned": 0, "admitted": 0,
           "metrics": ["kpi:ACME:subscription_nrr"]}  # fmt: skip
    store.insert_one(
        "runs",
        {"job": call_kpis.JOB, "started_at": "2026-12-02", "status": "ok",
         "detail_json": json.dumps(old)},
    )  # fmt: skip
    store.commit()
    done = [call_kpis.run(store, "ACME", lambda _: GOOD, model=None)[0] for _ in range(2)]
    assert [d["status"] for d in done] == ["extracted", "reused"]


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


def test_transcripts_reads_ir_transcript_and_prefers_full_copied_call(tmp_path: Path) -> None:
    kernel = KernelStore.create(tmp_path / "rank.db")
    try:
        kernel.begin()
        issuer_id = kernel.ensure_issuer("ACME")
        kernel.insert_rows(
            "documents",
            [
                # Q1: only an ir_transcript full call -> must be selected
                {
                    "id": 10,
                    "issuer_id": issuer_id,
                    "kind": "ir_transcript",
                    "source": "ir_doc",
                    "period_end": "2026-03-31",
                    "url": "https://ir.acme.example/q1-transcript.pdf",
                    "bytes_status": "copied",
                    "quality_tier": "issuer",
                },
                # Q2: ir_transcript prepared remarks vs roic full call -> full call wins
                {
                    "id": 20,
                    "issuer_id": issuer_id,
                    "kind": "ir_transcript",
                    "source": "ir_doc",
                    "period_end": "2026-06-30",
                    "url": "https://ir.acme.example/q2-prepared-remarks.pdf",
                    "bytes_status": "copied",
                    "quality_tier": "issuer",
                },
                {
                    "id": 21,
                    "issuer_id": issuer_id,
                    "kind": "earnings_call_transcript",
                    "source": "aggregator:roic",
                    "period_end": "2026-06-30",
                    "url": "https://www.roic.ai/quote/ACME/transcripts/2026-year/2-quarter",
                    "bytes_status": "copied",
                    "quality_tier": None,
                },
                # Q3: uncopied legacy stub vs copied roic full call -> copied full call wins
                {
                    "id": 30,
                    "issuer_id": issuer_id,
                    "kind": "earnings_call_transcript",
                    "source": "ir_doc",
                    "period_end": "2026-09-30",
                    "url": "https://www.roic.ai/quote/ACME/transcripts/2026-year/3-quarter",
                    "bytes_status": "not_attempted",
                    "quality_tier": "fmp_normalized",
                },
                {
                    "id": 31,
                    "issuer_id": issuer_id,
                    "kind": "earnings_call_transcript",
                    "source": "aggregator:roic",
                    "period_end": "2026-09-30",
                    "url": "https://www.roic.ai/quote/ACME/transcripts/2026-year/3-quarter",
                    "bytes_status": "copied",
                    "quality_tier": None,
                },
                # Q4: copied issuer full call vs copied roic full call -> issuer full call wins
                {
                    "id": 40,
                    "issuer_id": issuer_id,
                    "kind": "ir_transcript",
                    "source": "ir_doc",
                    "period_end": "2026-12-31",
                    "url": "https://ir.acme.example/q4-transcript.pdf",
                    "bytes_status": "copied",
                    "quality_tier": "issuer",
                },
                {
                    "id": 41,
                    "issuer_id": issuer_id,
                    "kind": "earnings_call_transcript",
                    "source": "aggregator:roic",
                    "period_end": "2026-12-31",
                    "url": "https://www.roic.ai/quote/ACME/transcripts/2026-year/4-quarter",
                    "bytes_status": "copied",
                    "quality_tier": None,
                },
            ],
        )
        kernel.commit()
        chosen = call_kpis.transcripts(kernel, issuer_id, 8)
        assert [(str(d["period_end"]), int(d["id"])) for d in chosen] == [
            ("2026-12-31", 40),
            ("2026-09-30", 31),
            ("2026-06-30", 21),
            ("2026-03-31", 10),
        ]
    finally:
        kernel.close()


def test_now_call_kpis_spec_matches_ai_acv_wording_shift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(loop, "protected", _never)
    now_specs = call_kpis.specs("NOW")
    assert len(now_specs) == 1
    assert {"Now Assist", "AI ACV"}.issubset(set(now_specs[0]["terms"]))

    kernel = KernelStore.create(tmp_path / "now.db")
    try:
        kernel.begin()
        issuer_id = kernel.ensure_issuer("NOW")
        doc_id = kernel.insert_one(
            "documents",
            {
                "issuer_id": issuer_id,
                "kind": "ir_transcript",
                "source": "ir_doc",
                "period_end": "2026-06-30",
                "url": "https://investor.servicenow.com/q2-2026-transcript.pdf",
                "bytes_status": "copied",
                "quality_tier": "issuer",
            },
        )
        passage_id = kernel.insert_one(
            "passages",
            {
                "document_id": doc_id,
                "kind": "transcript_turn",
                "speaker": "Bill McDermott",
                "locator_json": '{"speaker_role": "management"}',
                "text": "Customers with more than $1 million in AI ACV grew 55% year-over-year.",
            },
        )
        kernel.commit()

        asked: list[str] = []

        def writer(prompt: str) -> str:
            asked.append(prompt)
            return json.dumps(
                [
                    {
                        "metric": "kpi:NOW:now_assist_1m_acv_customers_growth",
                        "passage_id": passage_id,
                        "quote": "Customers with more than $1 million in AI ACV grew 55% year-over-year.",
                        "value_text": "55%",
                        "value": 55,
                        "kind": "reported",
                    }
                ]
            )

        done = call_kpis.run(kernel, "NOW", writer, model="test")
        assert len(asked) == 1
        assert [d["status"] for d in done] == ["extracted"]
        assert done[0]["admitted"] == 1
    finally:
        kernel.close()
