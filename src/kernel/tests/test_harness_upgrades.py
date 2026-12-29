"""Unit and regression tests for reconciled harness/DCF/citation/voice upgrades."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest

from kernel import (
    artifacts,
    dcf,
    dcf_assume,
    dcf_drivers,
    dcf_judge,
    drivers,
    llm,
    loop,
    research,
    thesis,
)
from kernel.store import KernelStore
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests.dcf_synthetic import ACV


def test_parenthesized_percent_and_split_scale_heading_pass_gate(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    try:
        store.begin()
        iid = store.ensure_issuer("MELI")
        store.insert_one("documents", {"id": 1, "issuer_id": iid, "kind": "sec_earnings_filing"})
        store.insert_one("documents", {"id": 2, "issuer_id": iid, "kind": "ir_presentation"})
        store.insert_rows(
            "passages",
            [
                {
                    "id": 738,
                    "document_id": 1,
                    "kind": "document_text",
                    "locator_json": "{}",
                    "text": "Condensed Consolidated Balance Sheets (in millions of U.S.",
                    "cells_json": None,
                },
                {
                    "id": 739,
                    "document_id": 1,
                    "kind": "document_text",
                    "locator_json": "{}",
                    "text": "dollars, except par value) Loans receivable, net of allowances of $4,710 and $3,057 12,451 8,855",
                    "cells_json": None,
                },
                {
                    "id": 183806,
                    "document_id": 2,
                    "kind": "deck_note",
                    "locator_json": "{}",
                    "text": "COGS + OPEX (percent) | YoY bridge: (3.5)%",
                    "cells_json": json.dumps(
                        [
                            {
                                "label": "COGS + OPEX",
                                "value": -3.5,
                                "unit": "percent",
                                "percent": True,
                                "scale": 1.0,
                            }
                        ]
                    ),
                },
            ],
        )
        store.commit()
        body = (
            "COGS + OPEX dragged margin by (3.5)% [p:183806]. "
            "Allowances were $4,710 million on $12,451 million of loans [p:739]."
        )
        failures, _ = artifacts.check(store, body, require_case=False, issuer_id=iid)
        assert failures == []
    finally:
        store.close()


def test_hyphenated_scale_and_percentile_series_metadata(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    try:
        store.begin()
        iid = store.ensure_issuer("MELI")
        store.insert_one(
            "documents", {"id": 21, "issuer_id": iid, "kind": "sec_10k", "period_end": "2025-12-31"}
        )
        store.insert_one(
            "passages",
            {
                "id": 9001,
                "document_id": 21,
                "kind": "paragraph",
                "locator_json": "{}",
                "text": "Latin America has a population of over 650 million people.",
            },
        )
        store.insert_one(
            "series",
            {
                "id": 8801,
                "series_key": "valuation:MELI:trailing_pe_percentile",
                "ticker": "MELI",
                "kind": "valuation",
                "observed_on": "2026-12-28",
                "value": 0.01639344,
                "unit": "ratio",
                "publisher": "kernel.valuation",
                "captured_at": "2026-12-28T00:00:00+00:00",
                "detail_json": json.dumps(
                    {"months": 61, "low": 40.654, "median": 74.88, "high": 857.4}
                ),
            },
        )
        store.commit()
        body = (
            "Growth spans a 650-million-person region [p:9001]. "
            "Trailing earnings at 40.7x sit at the 1.6% percentile of 61 month-ends since 2021 [s:8801]. "
            "The Q4 print is expected February 23, 2027, priced as of December 28, 2026."
        )
        fails, _ = artifacts.check(store, body, require_case=False)
        assert fails == []
    finally:
        store.close()


def test_split_heading_closed_paren_and_hyphen_range(tmp_path: Path) -> None:
    figs = list(
        artifacts.figures("Volume rose from 500-million to 1.2 billion and 500 to 650-million.")
    )
    assert [f.value for f in figs] == [500e6, 1.2e9, 500e6, 650e6]

    store = KernelStore.create(tmp_path / "k.db")
    try:
        store.begin()
        iid = store.ensure_issuer("ACME")
        store.insert_one(
            "documents", {"id": 31, "issuer_id": iid, "kind": "sec_10q", "period_end": "2026-09-30"}
        )
        store.insert_rows(
            "passages",
            [
                {
                    "id": 9101,
                    "document_id": 31,
                    "kind": "document_text",
                    "locator_json": "{}",
                    "text": "Summary (in billions) was $5.0. Note:",
                },
                {
                    "id": 9102,
                    "document_id": 31,
                    "kind": "document_text",
                    "locator_json": "{}",
                    "text": "1) Loans receivable were 5.0.",
                },
            ],
        )
        store.commit()
        fails, _ = artifacts.check(store, "Loans were $5.0 billion [p:9102].", require_case=False)
        assert [f.reason for f in fails] == ["figure_not_in_cited_source"]
    finally:
        store.close()


def test_negative_estimate_range_propagates_mark() -> None:
    marked, stray = artifacts._marked(  # pyright: ignore[reportPrivateUsage]
        "Scenario: post-SBC FCF stays at -8.0%--2.0% [e:scenario@FY2028] and -10.0%\u2013-5.0% [e:scenario@FY2027]."
    )
    assert stray == []
    assert [m for _, m in marked] == [
        ("scenario", "FY2028"),
        ("scenario", "FY2028"),
        ("scenario", "FY2027"),
        ("scenario", "FY2027"),
    ]


def test_prose_checks_bloat_absence_negatives_and_voice() -> None:
    long_body = ("word " * 1500) + "\n## Drivers\n| a | b |\n"
    fails = artifacts.prose_checks(long_body, max_words=1300)
    assert [f.reason for f in fails] == ["prose_too_long"]

    present = {
        "owner_dcf": drivers.owner_dcf_topic_hint({"cite": "[s:1]", "values": {"base": "$100"}}),
        "call_qa": "12 turns [p:541]",
        "npl_90d": "19.3% [f:27280]",
    }
    safe_prose = (
        "The DCF fair value is not available while under review; operating paths [s:1] stand. "
        "While 90+ day NPL was 19.3% [f:27280], vintage recovery is not disclosed. "
        "Country take rate is not disclosed in the earnings-call transcript [p:541]."
    )
    assert artifacts.prose_checks(safe_prose, present_topics=present) == []

    bad_prose = (
        "This brief does not cover earnings-call Q&A or past-due loans beyond ninety days. "
        "Without a DCF valuation, asymmetry turns on margins."
    )
    bad = artifacts.prose_checks(bad_prose, present_topics=present)
    assert {f.figure for f in bad} == {"call_qa", "npl_90d", "owner_dcf"}
    assert all(f.reason == "false_absence_claim" for f in bad)

    noisy = (
        "**Lead-in bold:** Margins compressed on 'P&L: Gross Profit ($M)' shifts.\n\n"
        "**Bold 1:** A [f:1] B [f:2] C [f:3] D [f:4] E [e:scenario@FY2028].\n\n"
        "F [f:1] G [f:2] H [f:3] I [f:4] J [f:5].\n\n"
        "K [f:1] L [f:2] M [f:3] N [f:4] O [f:5]."
    )
    voice_fails = artifacts.prose_checks(noisy, check_voice=True)
    assert {f.reason for f in voice_fails} == {"raw_table_label", "evidence_dump_sentence"}


def test_targeted_repair_splices_only_failing_paragraphs_and_handles_fact_tokens(
    tmp_path: Path,
) -> None:
    paras = [f"## Section {i}\nParagraph {i} stays untouched." for i in range(6)]
    paras[3] = "## Margin section\nReaching 13.5% demands sharp leverage."
    body = "\n\n".join(paras) + "\n\n## Drivers\n| a | b |"
    fail = artifacts.GateFailure(
        "13.5%", "Reaching 13.5% demands sharp leverage.", "uncited_figure"
    )

    def fake_writer(prompt: str, ticker: str) -> str:
        assert ticker == "MELI" and '"3"' in prompt and "Paragraph 0" not in prompt
        return json.dumps({"3": "Reaching higher margins demands sharp leverage."})

    repaired = loop.targeted_repair(body, [fail], fake_writer, "MELI")
    assert repaired is not None
    assert "Paragraph 0 stays untouched." in repaired
    assert "## Margin section\nReaching higher margins demands sharp leverage." in repaired
    assert "13.5%" not in repaired

    # Rejects unmatched sentence, false_absence_claim, and partial JSON replies
    unmatched = artifacts.GateFailure("99%", "Sentence not present anywhere.", "uncited_figure")
    assert loop.targeted_repair(body, [fail, unmatched], fake_writer, "MELI") is None
    abs_fail = artifacts.GateFailure(
        "call_qa", "Paragraph 0 stays untouched.", "false_absence_claim"
    )
    assert loop.targeted_repair(body, [abs_fail], fake_writer, "MELI") is None
    fail2 = artifacts.GateFailure("2", "Paragraph 2 stays untouched.", "uncited_figure")
    assert loop.targeted_repair(body, [fail, fail2], fake_writer, "MELI") is None

    store = KernelStore.create(tmp_path / "r.db")
    try:
        store.begin()
        iid = store.ensure_issuer("MELI")
        store.ensure_metrics([{"key": "fin:revenue", "family": "financial", "label": "revenue"}])
        fid = store.insert_one(
            "facts",
            {
                "issuer_id": iid,
                "metric_key": "fin:revenue",
                "period_end": "2026-09-30",
                "period_type": "Q3",
                "dims_json": "{}",
                "value": 10.75e9,
                "unit": "USD",
                "currency": "USD",
                "kind": "reported",
                "status": "admitted",
            },
        )
        store.commit()
        tok_paras = list(paras)
        tok_paras[2] = f"Revenue hit {{f:{fid}}} while margins rose 13.5%."
        tok_body = "\n\n".join(tok_paras)
        rendered_sent, _ = artifacts.render_facts(store, tok_paras[2])
        tok_fail = artifacts.GateFailure("13.5%", rendered_sent, "uncited_figure")
        got = loop.targeted_repair(
            tok_body,
            [tok_fail],
            lambda _p, _t: json.dumps({"2": f"Revenue hit {{f:{fid}}} as margins rose."}),
            "MELI",
            store=store,
        )
        assert got is not None and f"Revenue hit {{f:{fid}}} as margins rose." in got
    finally:
        store.close()


def test_dcf_edit_preserves_and_prunes_reasons_and_packet_run_emits_them(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "NOW")
    try:
        kit.evidence(store, "NOW")
        dollars = {k: v for k, v in ACV.items() if k not in ("adr_ratio", "fx_to_usd")}
        src: dict[str, Any] = {
            "kind": "evidence_notes",
            "reasons": {
                "ytd:operating_cash_flow_m": "Adjusted corporate OCF excluding deposits.",
                "beta": "Keep untouched WACC reason.",
                "base:exit_multiple": "Stale exit reason.",
                "exit_multiple": "Stale bare exit reason.",
                "consensus:eps": "Stale old consensus EPS note.",
            },
            "missing_facts": {"Segment margins": "Not split by product."},
        }
        dcf.save(store, "NOW", "driver:acv", dollars, on=kit.ON, price_cite="[s:1]", source=src)
        edited = dcf.edit(store, "NOW", {"bull:exit_multiple": "16.0"}, on=kit.ON)
        assert not isinstance(edited, dict)
        detail = json.loads(edited["detail_json"])
        assert (
            detail["source"]["reasons"]["ytd:operating_cash_flow_m"]
            == src["reasons"]["ytd:operating_cash_flow_m"]
        )
        assert detail["price_cite"] == "[s:1]"
        pkt = dcf_judge.packet_run(store, edited, on=kit.ON, gate=False)
        assert "run:source:price_cite" in pkt.run_fields
        assert "run:source:reason:ytd:operating_cash_flow_m" in pkt.run_fields
        assert "run:source:missing_facts:Segment margins" in pkt.run_fields

        updated = dcf.edit(
            store,
            "NOW",
            {"base:exit_multiple": "11.5"},
            on=kit.ON,
            note={"assumption_pass": {"model": "test"}, "price_cite": "[s:99]"},
        )
        assert not isinstance(updated, dict)
        detail2 = json.loads(updated["detail_json"])
        assert detail2["source"]["reasons"] == {
            "ytd:operating_cash_flow_m": "Adjusted corporate OCF excluding deposits.",
            "beta": "Keep untouched WACC reason.",
        }
        assert detail2["price_cite"] == "[s:99]"
    finally:
        store.close()


def test_dcf_assume_stale_tagging_crosschecks_meli_spec_and_fact_tokens(tmp_path: Path) -> None:
    meli_spec = dcf_drivers.load_spec("MELI")
    assert meli_spec is not None
    assert dict(meli_spec.historical_metrics)["credit_book"] == "kpi:MELI:total_credit_portfolio"
    cross_metrics = {m for _, m in meli_spec.cross_checks}
    assert {
        "kpi:MELI:credit_portfolio_15_90_day_npl",
        "kpi:MELI:credit_portfolio_90_day_npl",
    } <= cross_metrics

    store = kit.store_for(tmp_path, "NOW")
    try:
        kit.evidence(store, "NOW")
        iid = store.issuer_id("NOW")
        assert iid is not None
        store.begin()
        store.ensure_metrics(
            [
                {"key": "fin:revenue", "family": "financial", "label": "revenue"},
                {"key": "kpi:NOW:cRPO_growth_cc", "family": "kpi", "label": "cRPO"},
            ]
        )
        # Stale >3yr fact should be tagged [STALE] in _reported
        store.insert_one(
            "facts",
            {
                "issuer_id": iid,
                "metric_key": "fin:revenue",
                "period_end": "2021-12-31",
                "period_type": "FY",
                "dims_json": "{}",
                "value": 5_896_000_000.0,
                "unit": "USD",
                "currency": "USD",
                "kind": "reported",
                "status": "admitted",
            },
        )
        # Multi-year annual + recent cross-check points
        for end, ptype, val in (
            ("2023-12-31", "FY", 0.24),
            ("2024-12-31", "FY", 0.22),
            ("2025-12-31", "FY", 0.21),
            ("2026-03-31", "Q1", 0.20),
            ("2026-06-30", "Q2", 0.19),
            ("2026-09-30", "Q3", 0.18),
        ):
            store.insert_one(
                "facts",
                {
                    "issuer_id": iid,
                    "metric_key": "kpi:NOW:cRPO_growth_cc",
                    "period_end": end,
                    "period_type": ptype,
                    "dims_json": "{}",
                    "value": val,
                    "unit": "ratio",
                    "currency": None,
                    "kind": "reported",
                    "status": "admitted",
                },
            )
        store.commit()
        dollars = {k: v for k, v in ACV.items() if k not in ("adr_ratio", "fx_to_usd")} | {
            "beta": 1.1,
            "bear:exit_multiple_y5": 10.0,
            "base:exit_multiple_y5": 14.0,
            "bull:exit_multiple_y5": 18.0,
        }
        kit.saved(store, "NOW", "driver:acv", dollars)
        now_spec = dcf_drivers.load_spec("NOW")
        assert now_spec is not None
        ctx = dcf_assume.context(store, "NOW", dollars, on="2026-11-19", spec=now_spec)
        assert "2021-12-31" in ctx and "[STALE" in ctx
        # Multi-year FY points stay visible alongside recent quarters
        assert "FY 2023-12-31" in ctx and "Q3 2026-09-30" in ctx

        # {f:id} token renders cleanly inside dcf_assume prose and records
        rev_fact = max(
            (
                f
                for f in dcf_assume.facts.get(store, "NOW", ["fin:revenue"]).facts
                if f.period_type == "FY"
            ),
            key=lambda f: f.period_end,
        )
        levers = {
            v.key: {
                case: [dollars[f"{case}:{v.key}:y{y}"] for y in dcf_assume.dcf_archetypes.ANCHORS]
                if v.key not in ("exit_multiple", "exit_multiple_y5")
                else dollars[f"{case}:{v.key}"]
                for case in dcf_assume.dcf_drivers.CASES
            }
            for v in now_spec.levers
        }
        levers["exit_multiple"]["bull"] = 16.0
        reply: dict[str, Any] = {
            "levers": levers,
            "narrative": f"Revenue reached {{f:{rev_fact.fact_id}}}. Expansion carries the case.",
            "reasoning": "Expansion is the largest value driver.",
            "consensus_comparison": "Both revenue and earnings reflect our expansion path.",
            "owner_conflicts": [],
            "assumption_records": [
                {
                    "field": v.key,
                    "anchor_class": "reported_fact" if i == 0 else "judgment",
                    "anchor": f"Revenue reached {{f:{rev_fact.fact_id}}}."
                    if i == 0
                    else "Judgment anchored on operating record.",
                    "counter_argument": "Slower renewals would lower value.",
                    "confidence": "medium" if i == 0 else "low",
                    "observable": "Quarterly release.",
                }
                for i, v in enumerate(now_spec.levers)
            ],
        }
        got = dcf_assume.propose(
            store, "NOW", on=kit.ON, complete=lambda _p: llm.Completion(json.dumps(reply), "test")
        )
        assert got["record_issues"] == [] and got["withheld"] == {}
        assert f"[f:{rev_fact.fact_id}]" in got["prose"]["narrative"]
    finally:
        store.close()


def test_thesis_require_if_checked_fails_loudly(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    try:
        store.begin()
        iid = store.ensure_issuer("MELI")
        store.insert_one(
            "thesis_checks",
            {
                "issuer_id": iid,
                "period_end": "2026-09-30",
                "line_key": "case",
                "status": "intact",
                "thesis_sha256": "abc",
                "checked_at": "2026-12-28T00:00:00",
            },
        )
        store.commit()
        with pytest.raises(RuntimeError, match="KERNEL_THESIS_ROOT"):
            thesis.require_if_checked(store, "MELI", None)
    finally:
        store.close()


def test_research_lender_aliases_call_qa_ordering_and_plan_first(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    try:
        store.begin()
        iid = store.ensure_issuer("MELI")
        store.ensure_metrics(
            [
                {"key": "fin:revenue", "family": "financial", "label": "revenue"},
                {
                    "key": "kpi:MELI:credit_portfolio_15_90_day_npl",
                    "family": "kpi",
                    "label": "15-90d NPL",
                },
                {
                    "key": "kpi:MELI:credit_portfolio_90_day_npl",
                    "family": "kpi",
                    "label": "90+ NPL",
                },
                {"key": "kpi:MELI:npl_15_90", "family": "kpi", "label": "old 15-90"},
            ]
        )
        store.insert_rows(
            "facts",
            [
                {
                    "issuer_id": iid,
                    "metric_key": "fin:revenue",
                    "period_end": "2026-09-30",
                    "period_type": "Q3",
                    "dims_json": "{}",
                    "value": 10e9,
                    "unit": "USD",
                    "currency": "USD",
                    "kind": "reported",
                    "status": "admitted",
                },
                {
                    "issuer_id": iid,
                    "metric_key": "kpi:MELI:npl_15_90",
                    "period_end": "2026-03-31",
                    "period_type": "Q1",
                    "dims_json": "{}",
                    "value": 8.0,
                    "unit": "percent",
                    "currency": None,
                    "kind": "reported",
                    "status": "admitted",
                },
                {
                    "issuer_id": iid,
                    "metric_key": "kpi:MELI:credit_portfolio_15_90_day_npl",
                    "period_end": "2026-09-30",
                    "period_type": "Q3",
                    "dims_json": "{}",
                    "value": 7.0,
                    "unit": "percent",
                    "currency": None,
                    "kind": "reported",
                    "status": "admitted",
                },
                {
                    "issuer_id": iid,
                    "metric_key": "kpi:MELI:credit_portfolio_90_day_npl",
                    "period_end": "2026-09-30",
                    "period_type": "Q3",
                    "dims_json": "{}",
                    "value": 19.3,
                    "unit": "percent",
                    "currency": None,
                    "kind": "reported",
                    "status": "admitted",
                },
            ],
        )
        store.insert_one(
            "documents",
            {"id": 8, "issuer_id": iid, "kind": "sec_annual_report", "period_end": "2025-12-31"},
        )
        store.insert_one(
            "passages",
            {
                "id": 540,
                "document_id": 8,
                "kind": "filing_section",
                "locator_json": json.dumps({"part": "I", "item": "1"}),
                "text": "MercadoLibre operates commerce and fintech in Latin America.",
            },
        )
        store.insert_one(
            "documents",
            {"id": 9, "issuer_id": iid, "kind": "ir_transcript", "period_end": "2026-09-30"},
        )
        store.insert_one(
            "passages",
            {
                "id": 541,
                "document_id": 9,
                "kind": "turn",
                "locator_json": "{}",
                "speaker": "CEO",
                "text": "Credit quality held.",
            },
        )
        store.commit()
        bundle = research.evidence(store, "MELI", dt.date(2026, 12, 28))
        lender = bundle["margin_bridge"]["lender"]
        assert lender["npl_15_90d"]["value"] == 7.0
        assert lender["npl_90d"]["value"] == 19.3
        keys = list(bundle.keys())
        assert keys.index("call_qa") < keys.index("sections") < keys.index("financials")

        seen: list[str] = []

        def fake_writer(prompt_text: str, _ticker: str) -> str:
            seen.append(prompt_text)
            if len(seen) == 1:
                return json.dumps({"deciding_question": "Does credit quality hold?"})
            return "## The case in brief\nCredit quality held per management [p:541]."

        memo = research.write(
            store, "MELI", fake_writer, today=dt.date(2026, 12, 28), model="test", plan_first=True
        )
        assert memo.status == "saved"
        assert len(seen) == 2
        assert "<claim_plan>" in seen[1] and "`[f:id]`" in seen[1]
    finally:
        store.close()


def test_drivers_next_quarter_consensus_revenue_only(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    try:
        store.begin()
        store.ensure_issuer("MELI")
        store.insert_rows(
            "series",
            [
                {
                    "id": 9501,
                    "series_key": "consensus:MELI:revenue_q:2026-12-31",
                    "ticker": "MELI",
                    "kind": "consensus",
                    "observed_on": "2026-12-28",
                    "value": 11.96e9,
                    "unit": "USD",
                    "currency": "USD",
                    "publisher": "yahoo_finance",
                    "captured_at": "2026-12-28T00:00:00+00:00",
                },
                {
                    "id": 9502,
                    "series_key": "consensus:MELI:eps_q:2026-12-31",
                    "ticker": "MELI",
                    "kind": "consensus",
                    "observed_on": "2026-12-28",
                    "value": 10.12,
                    "unit": "USD",
                    "currency": "USD",
                    "publisher": "yahoo_finance",
                    "captured_at": "2026-12-28T00:00:00+00:00",
                },
            ],
        )
        store.commit()
        nxt, cells = drivers._next_quarter_consensus(  # pyright: ignore[reportPrivateUsage]
            store, "MELI", ["2026-09-30"], dt.date(2026, 12, 28)
        )
        assert nxt == "2026-12-31"
        assert "fin:revenue" in cells and "fin:eps_diluted" not in cells
    finally:
        store.close()


def test_topic_absence_rejects_noun_adjuncts_and_catches_90_plus() -> None:
    present = {
        "owner_dcf": "owner DCF [s:1] is stored",
        "call_qa": "12 turns [p:541]",
        "npl_90d": "19.3% [f:27280]",
    }
    valid_sentences = (
        "Management gave no DCF guidance on long-term terminal multiples. "
        "We see no DCF override needed after the quarter. "
        "Management offered no earnings-call commentary on Brazil take rates. "
        "There is no transcript disclosure of segment-level credit margins. "
        "MercadoLibre does not disclose country-level losses over 90 days."
    )
    assert artifacts.prose_checks(valid_sentences, present_topics=present) == []

    bad = artifacts.prose_checks(
        "This brief does not cover 90+ day delinquencies.",
        present_topics=present,
    )
    assert [(f.figure, f.reason) for f in bad] == [("npl_90d", "false_absence_claim")]


def test_targeted_repair_allowlist_and_clustered_paragraph_cap() -> None:
    paras = [f"## Section {i}\nParagraph {i} stays untouched." for i in range(10)]
    for idx in range(7):
        paras[idx] = f"## Section {idx}\nLine {idx} cited 13.{idx}% and 14.{idx}%."
    body = "\n\n".join(paras)

    # Structural/non-local reasons MUST bail out to loop.revision()
    for reason in (
        "table_cell_ambiguous",
        "verdict_mismatch: met",
        "case_unported_not_stated",
        "estimate_outside_forward_lane",
        "estimate_not_recorded",
    ):
        fail = artifacts.GateFailure("13.0%", "Line 0 cited 13.0% and 14.0%.", reason)
        assert loop.targeted_repair(body, [fail], lambda _p, _t: "{}", "MELI") is None

    # 11 failures clustered across 7 paragraphs (<= 8 paragraphs, <= 16 failures) succeed
    clustered = [
        artifacts.GateFailure(f"13.{i}%", f"Line {i} cited 13.{i}% and 14.{i}%.", "uncited_figure")
        for i in range(7)
    ] + [
        artifacts.GateFailure(
            f"14.{i}%", f"Line {i} cited 13.{i}% and 14.{i}%.", "figure_not_in_cited_source"
        )
        for i in range(4)
    ]
    assert len(clustered) == 11
    reply = json.dumps({str(i): f"Line {i} kept qualitative." for i in range(7)})
    repaired = loop.targeted_repair(body, clustered, lambda _p, _t: reply, "MELI")
    assert repaired is not None
    assert "## Section 0\nLine 0 kept qualitative." in repaired
    assert "Paragraph 9 stays untouched." in repaired
    # Tighter max_paragraphs=4 cap rejects 7 paragraphs
    assert (
        loop.targeted_repair(body, clustered, lambda _p, _t: reply, "MELI", max_paragraphs=4)
        is None
    )


def test_research_prose_revision_preserves_forward_estimates_and_rescue_saves(
    tmp_path: Path,
) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    try:
        store.begin()
        iid = store.ensure_issuer("MELI")
        store.ensure_metrics([{"key": "fin:revenue", "family": "financial", "label": "revenue"}])
        fid = store.insert_one(
            "facts",
            {
                "issuer_id": iid,
                "metric_key": "fin:revenue",
                "period_end": "2026-09-30",
                "period_type": "Q3",
                "dims_json": "{}",
                "value": 10e9,
                "unit": "USD",
                "currency": "USD",
                "kind": "reported",
                "status": "admitted",
            },
        )
        store.insert_one(
            "documents",
            {"id": 8, "issuer_id": iid, "kind": "sec_annual_report", "period_end": "2026-09-30"},
        )
        store.insert_one(
            "passages",
            {
                "id": 540,
                "document_id": 8,
                "kind": "filing_section",
                "locator_json": json.dumps({"part": "I", "item": "1"}),
                "text": "MercadoLibre operates commerce and fintech in Latin America.",
            },
        )
        store.commit()

        # Draft 0 triggers voice check (raw_table_label) while containing a valid forward [e:scenario@FY2028]
        # Revision 1 fixes voice but still leaves 1 uncited figure on the last attempt -> rescue pass fixes it!
        def make_draft(p2: str, p5: str) -> str:
            paras = [
                f"## The case in brief\nRevenue was $10.0 billion [f:{fid}].",
                "## How it makes money\nCommerce and payments scale together [p:540].",
                p2,
                "## What the numbers say\nOperating leverage held across regions [p:540].",
                "## Forward scenarios\n"
                f"Scenario: from $10.0 billion [f:{fid}], revenue could reach $15.0 billion [e:scenario@FY2028].",
                p5,
            ]
            return "\n\n".join(paras)

        prompts: list[str] = []

        def fake_writer(prompt_text: str, _ticker: str) -> str:
            prompts.append(prompt_text)
            if len(prompts) == 1:
                return make_draft(
                    "## Margin\nCompressed on 'P&L: Gross Profit ($M)' pressure.",
                    "## What to watch\nWatch margin stability [p:540].",
                )
            if len(prompts) == 2:
                # Revision 1 prompt MUST NOT tell the writer to drop valid [e:scenario@FY2028]
                assert "estimate_not_recorded" not in prompt_text
                assert "takes no estimates of your own" not in prompt_text
                return make_draft(
                    "## Margin\nGross profit pressure came from shipping subsidies [p:540].",
                    "## What to watch\nWatch whether margin stays above 80%.",
                )
            # Final rescue pass receives ONLY paragraph 5 as JSON targeted_repair
            assert "<paragraphs_to_repair>" in prompt_text and '"5"' in prompt_text
            return json.dumps({"5": "Watch whether margin holds steady [p:540]."})

        memo = research.write(
            store, "MELI", fake_writer, today=dt.date(2026, 12, 28), model="test", plan_first=False
        )
        assert memo.status == "saved"
        assert len(prompts) == 3  # initial + prose revision + final targeted_repair rescue
    finally:
        store.close()


def test_dcf_assume_renders_fact_tokens_in_conflicts_and_revision_reason(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "NOW")
    try:
        kit.evidence(store, "NOW")
        dollars = {k: v for k, v in ACV.items() if k not in ("adr_ratio", "fx_to_usd")} | {
            "beta": 1.1,
            "bear:exit_multiple_y5": 10.0,
            "base:exit_multiple_y5": 14.0,
            "bull:exit_multiple_y5": 18.0,
        }
        kit.saved(
            store,
            "NOW",
            "driver:acv",
            dollars,
            source={"overrides": [{"key": "beta", "to": 1.1, "reason": "Owner beta"}]},
        )
        rev_fact = max(
            (
                f
                for f in dcf_assume.facts.get(store, "NOW", ["fin:revenue"]).facts
                if f.period_type == "FY"
            ),
            key=lambda f: f.period_end,
        )
        now_spec = dcf_drivers.load_spec("NOW")
        assert now_spec is not None
        levers: dict[str, dict[str, Any]] = {
            v.key: {
                case: [dollars[f"{case}:{v.key}:y{y}"] for y in dcf_assume.dcf_archetypes.ANCHORS]
                if v.key not in ("exit_multiple", "exit_multiple_y5")
                else dollars[f"{case}:{v.key}"]
                for case in dcf_assume.dcf_drivers.CASES
            }
            for v in now_spec.levers
        }
        p1_levers: dict[str, dict[str, Any]] = json.loads(json.dumps(levers))
        p1_levers["expansion"]["bear"] = [0.22, 0.10, 0.20, 0.08]
        p2_levers: dict[str, dict[str, Any]] = json.loads(json.dumps(levers))
        p2_levers["expansion"]["bear"] = [0.22, 0.18, 0.14, 0.08]
        base_reply: dict[str, Any] = {
            "levers": p1_levers,
            "narrative": f"Revenue reached {{f:{rev_fact.fact_id}}}. Expansion carries the case.",
            "reasoning": "Expansion is the largest value driver.",
            "consensus_comparison": "Both revenue and earnings reflect our expansion path.",
            "owner_conflicts": [
                {
                    "input": "beta",
                    "proposed": 1.2,
                    "conflict": f"Revenue scale {{f:{rev_fact.fact_id}}} supports higher beta.",
                }
            ],
            "assumption_records": [
                {
                    "field": v.key,
                    "anchor_class": "judgment",
                    "anchor": "Judgment anchored on operating record.",
                    "counter_argument": "Slower renewals would lower value.",
                    "confidence": "low",
                    "observable": "Quarterly release.",
                }
                for v in now_spec.levers
            ],
        }
        p2_reply = {
            **base_reply,
            "levers": p2_levers,
            "revision_reason": f"Smoothed V-shaped bear path anchored to {{f:{rev_fact.fact_id}}}.",
            "review_reasons": {
                "implied_g": "Exit multiple reflects durable reinvestment runway.",
                "fade_check": "Exit multiple reflects durable reinvestment runway.",
                "cross_check_gap": "Cross-check uses a lower multiple than the growth exit.",
                "bear_implied_g_above_base": "Bear margin lowers Y10 FCF base.",
                "implied_q4": "Q4 seasonality lifts billings.",
                "wc_sanity": "Working capital ratios reflect latest quarter.",
                "negative_cash_floor": "Revolving credit covers peak capex.",
            },
        }
        replies = [json.dumps(base_reply), json.dumps(p2_reply)]
        got = dcf_assume.propose(
            store,
            "NOW",
            on=kit.ON,
            complete=lambda _p: llm.Completion(replies.pop(0), "test"),
            review=True,
        )
        assert "{f:" not in got["conflicts"]["beta"]["conflict"]
        assert f"[f:{rev_fact.fact_id}]" in got["conflicts"]["beta"]["conflict"]
        assert "{f:" not in str(got["audit"]["revision_reason"])
        assert f"[f:{rev_fact.fact_id}]" in str(got["audit"]["revision_reason"])
        row = dcf_assume.save(store, "NOW", got, on=kit.ON)
        assert f"{{f:{rev_fact.fact_id}}}" not in str(row["detail_json"])
    finally:
        store.close()
