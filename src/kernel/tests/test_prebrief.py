"""The pre-earnings brief: print-date estimate, the due window, the gate, and one refresh."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from kernel import journal, market, prebrief
from kernel.store import KernelStore


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.begin()
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    kernel.insert_rows(
        "documents",
        [
            {
                "id": 1,
                "issuer_id": 1,
                "kind": "sec_earnings_filing",
                "sha256": "a" * 64,
                "url": "https://example.com/q4-2025.htm",
                "period_end": "2025-12-31",
                "filed_at": "2026-01-29T21:05:00+00:00",
            },
            {
                "id": 2,
                "issuer_id": 1,
                "kind": "sec_earnings_filing",
                "sha256": "b" * 64,
                "url": "https://example.com/q3-2026.htm",
                "period_end": "2026-09-30",
                "filed_at": "2026-10-29T20:05:00+00:00",
            },
        ],
    )
    kernel.insert_rows(
        "passages",
        [
            {
                "id": 1,
                "document_id": 2,
                "kind": "page_text",
                "locator_json": '{"page": 1}',
                "text": "We expect fourth-quarter revenue between $1.3 and $1.4 billion.",
            }
        ],
    )
    kernel.index_passages()
    kernel.insert_rows(
        "metrics", [{"key": "fin:revenue", "family": "financial", "label": "revenue"}]
    )
    kernel.insert_rows(
        "facts",
        [
            {
                "id": 1,
                "issuer_id": 1,
                "metric_key": "fin:revenue",
                "period_end": "2026-09-30",
                "period_type": "Q3",
                "value": 1.2e9,
                "unit": "USD",
                "currency": "USD",
                "kind": "reported",
                "status": "admitted",
                "document_id": 2,
            }
        ],
    )
    kernel.insert_rows(
        "artifacts",
        [
            {
                "id": 1,
                "issuer_id": 1,
                "kind": "post_earnings_readout",
                "period_end": "2026-09-30",
                "body_md": "## What changed\n\nx\n\n## What to verify next quarter\n\n"
                "- Revenue above $1.2 billion [f:1].\n",
                "citations_json": "{}",
                "input_sha256": "x",
                "verification": "gate-v4",
                "created_at": "2026-10-30T00:00:00+00:00",
            }
        ],
    )
    kernel.commit()
    yield kernel
    kernel.close()


def test_schedule_is_last_years_acceptance_plus_364_days(store: KernelStore) -> None:
    plan = prebrief.schedule(store, "ACME")
    assert plan is not None
    assert (plan.period_end, plan.last_period) == ("2026-12-31", "2026-09-30")
    assert (plan.expected_print, plan.due) == ("2027-01-28", "2027-01-25")
    assert prebrief.schedule(store, "NOPE") is None


def test_window_gate_reuse_refresh_and_printed(store: KernelStore) -> None:
    prompts: list[str] = []

    def writer(prompt: str, ticker: str) -> str:
        prompts.append(prompt)
        if len(prompts) == 1:  # the first body has an uncited figure
            return "## What this quarter must show\n\nRevenue must top $1.2 billion."
        return "## What this quarter must show\n\nRevenue was $1.2 billion last quarter [f:1]."

    def write(day: str) -> prebrief.BriefResult:
        as_of = dt.date.fromisoformat(day)
        return prebrief.write(store, "ACME", writer, as_of=as_of, model="fake")

    assert write("2027-01-10").status == "not_due" and not prompts
    first = write("2027-01-25")
    assert (first.status, first.revisions, first.period_end) == ("saved", 1, "2026-12-31")
    assert "uncited_figure" in prompts[1]
    assert "no consensus estimate for this quarter" in prompts[0]
    assert '"standing_guidance":' in prompts[0]
    assert '"calendar":' in prompts[0]
    assert '"guidance_passages":' not in prompts[0]
    assert '"last_readout":' not in prompts[0]
    assert write("2027-01-26").status == "reused" and len(prompts) == 2

    journal.add(store, body="Ask about pricing", kind="question", ticker="ACME")
    assert write("2027-01-25").status == "kept"  # changed evidence waits for the last day
    refreshed = write("2027-01-27")
    assert refreshed.status == "saved" and refreshed.artifact_id != first.artifact_id
    assert "Ask about pricing" in prompts[-1]
    rows = store.artifacts_for(1, prebrief.KIND)
    assert len(rows) == 2 and {str(r["period_end"]) for r in rows} == {"2026-12-31"}
    assert write("2027-01-29").status == "reused"  # past the estimate, but not yet filed
    journal.add(store, body="Ask about churn", kind="question", ticker="ACME")
    assert write("2027-01-30").status == "kept"  # one refresh per quarter, even when late
    assert len(prompts) == 3
    store.begin()
    store.insert_rows(
        "documents",
        [
            {
                "issuer_id": 1,
                "kind": "sec_earnings_filing",
                "sha256": "c" * 64,
                "period_end": "2026-12-31",
                "filed_at": "2027-02-02T21:05:00+00:00",
            }
        ],
    )
    store.commit()
    assert write("2027-02-03").status == "printed"


def test_prebrief_bundle_uses_snapshot_standing_guidance_calendar_and_consensus(
    store: KernelStore,
) -> None:
    """PR 2: prebrief.bundle() reads structured standing_guidance, calendar, and annual_consensus
    from snapshot.build() (with 52/53-week target matching, pre-dedup made_period cap, raw-unit
    gateable annual consensus, and no FTS guidance_passages, last_readout slice, or open_loops)."""
    from kernel import commitments, loop

    store.begin()
    f_guid = store.insert_one(
        "facts",
        {
            "issuer_id": 1,
            "document_id": 2,
            "metric_key": "fin:revenue",
            "period_end": "2026-12-31",
            "period_type": "Q4",
            "value": 1.35e9,
            "unit": "USD",
            "currency": "USD",
            "kind": "management_claim",
            "status": "admitted",
            "extractor": "test",
        },
    )
    f_cand = store.insert_one(
        "facts",
        {
            "issuer_id": 1,
            "document_id": 2,
            "metric_key": "fin:revenue",
            "period_end": "2026-12-31",
            "period_type": "Q4",
            "value": 1.40e9,
            "unit": "USD",
            "currency": "USD",
            "kind": "management_claim",
            "status": "candidate",
            "extractor": "test",
        },
    )
    store.insert_rows(
        "guidance",
        [
            # 52/53-week target_period_end (2026-12-27 vs plan.period_end 2026-12-31) must be kept.
            {
                "issuer_id": 1,
                "document_id": 2,
                "passage_id": 1,
                "fact_id": f_guid,
                "metric_key": "fin:revenue",
                "segment_dim": "",
                "made_period_end": "2026-09-30",
                "made_at": "2026-10-29",
                "target_period_end": "2026-12-27",
                "target_span": "quarter",
                "comparator": "range",
                "low": 1.3e9,
                "high": 1.4e9,
                "unit": "USD",
                "currency": "USD",
                "accounting_basis": "gaap",
                "fx_basis": "reported",
                "speaker": "CFO",
                "quote": "We expect fourth-quarter revenue between $1.3 and $1.4 billion.",
                "status": "active",
                "created_at": "2026-10-29T21:00:00Z",
            },
            # Undated future release row in the same slot must NOT evict Q3's guidance.
            {
                "issuer_id": 1,
                "document_id": 2,
                "passage_id": 1,
                "fact_id": f_guid,
                "metric_key": "fin:revenue",
                "segment_dim": "",
                "made_period_end": "2026-12-31",
                "made_at": None,
                "target_period_end": "2026-12-27",
                "target_span": "quarter",
                "comparator": "eq",
                "low": 9.9e9,
                "high": None,
                "unit": "USD",
                "currency": "USD",
                "accounting_basis": "gaap",
                "fx_basis": "reported",
                "speaker": "CFO",
                "quote": "Future Q4 release row.",
                "status": "active",
                "created_at": "2027-01-20T00:00:00Z",
            },
            # Non-admitted fact_id falls back to [p:1] (never un-gateable [g:id]).
            {
                "issuer_id": 1,
                "document_id": 2,
                "passage_id": 1,
                "fact_id": f_cand,
                "metric_key": "fin:revenue",
                "segment_dim": "cloud",
                "made_period_end": "2026-09-30",
                "made_at": "2026-10-29",
                "target_period_end": "2026-12-31",
                "target_span": "quarter",
                "comparator": "eq",
                "low": 5.0e8,
                "high": None,
                "unit": "USD",
                "currency": "USD",
                "accounting_basis": "gaap",
                "fx_basis": "reported",
                "speaker": "CFO",
                "quote": "Cloud guidance.",
                "status": "active",
                "created_at": "2026-10-29T21:00:00Z",
            },
            # Expired prior-quarter guidance (no fact/passage -> cite None) must be excluded.
            {
                "issuer_id": 1,
                "document_id": 1,
                "passage_id": None,
                "fact_id": None,
                "metric_key": "fin:revenue",
                "segment_dim": "",
                "made_period_end": "2025-12-31",
                "made_at": "2026-01-29",
                "target_period_end": "2026-03-31",
                "target_span": "quarter",
                "comparator": "eq",
                "low": 1.0e9,
                "high": None,
                "unit": "USD",
                "currency": "USD",
                "accounting_basis": "gaap",
                "fx_basis": "reported",
                "speaker": "CFO",
                "quote": "Old Q1 guidance.",
                "status": "active",
                "created_at": "2026-01-29T21:00:00Z",
            },
        ],
    )
    store.add_series(
        [
            {
                "series_key": "consensus:ACME:eps:2026-12-31",
                "ticker": "ACME",
                "kind": "consensus",
                "period_end": "2026-12-31",
                "observed_on": "2027-01-20",
                "value": 4.5,
                "unit": "per_share",
                "currency": "USD",
                "publisher": "yahoo",
                "detail_json": json.dumps({"trend": {"90": 4.2}}),
                "captured_at": "2027-01-20T00:00:00+00:00",
                "supersedes_id": None,
            },
            {
                "series_key": "consensus:ACME:revenue:2026-12-31",
                "ticker": "ACME",
                "kind": "consensus",
                "period_end": "2026-12-31",
                "observed_on": "2027-01-20",
                "value": 6.0e9,
                "unit": "amount",
                "currency": "USD",
                "publisher": "yahoo",
                "detail_json": None,
                "captured_at": "2027-01-20T00:00:00+00:00",
                "supersedes_id": None,
            },
        ]
    )
    store.commit()

    # Direct standing_guidance cite fallback check (never [g:id]).
    all_guid = commitments.standing_guidance(store, "ACME", max_made_period="2026-09-30")
    by_seg_target = {(g["segment_dim"], g["target_period_end"]): g for g in all_guid}
    assert by_seg_target[("", "2026-12-27")]["cite"] == f"[f:{f_guid}]"
    assert by_seg_target[("", "2026-12-27")]["low"] == 1.3e9  # Q3 kept, not evicted by undated Q4
    assert by_seg_target[("cloud", "2026-12-31")]["cite"] == "[p:1]"
    assert by_seg_target[("", "2026-03-31")]["cite"] is None

    # loop.evidence(include_passages=False) preserves sources while skipping passages.
    ev_no_p = loop.evidence(store, "ACME", "2026-09-30", include_passages=False)
    assert ev_no_p["passages"] == [] and len(ev_no_p["sources"]) == 1

    plan = prebrief.schedule(store, "ACME")
    assert plan is not None
    b = prebrief.bundle(store, plan, dt.date(2027, 1, 25))
    assert "guidance_passages" not in b
    assert "last_readout" not in b
    assert "open_loops" not in b
    assert "passages" not in b
    assert "question_passages" not in b
    assert len(b["standing_guidance"]) == 2
    assert b["calendar"]["latest_quarter_end"] == "2026-09-30"
    assert b["calendar"]["current_fy_end"] == "2026-12-31"
    est_by_m = {e["measure"]: e for e in b["annual_consensus"]["estimates"]}
    assert est_by_m["eps"]["value"] == 4.5 and est_by_m["eps"]["unit"] == "per_share"
    assert est_by_m["revenue"]["value"] == 6.0e9 and est_by_m["revenue"]["unit"] == "amount"
    assert "ago_90d" not in est_by_m["eps"]
    assert "Non-GAAP" in str(b["annual_consensus"]["basis_note"])

    # End-to-end save gate: citing standing_guidance + annual_consensus revenue & EPS passes!
    eps_cite = est_by_m["eps"]["cite"]
    rev_cite = est_by_m["revenue"]["cite"]
    res = prebrief.write(
        store,
        "ACME",
        lambda _p, _t: (
            "## What is priced in ahead of the print\n\n"
            f"Management guided Q4 revenue to {{f:{f_guid}}}, while FY2026 street consensus "
            f"sits at $6.0 billion in revenue {rev_cite} and $4.50 in EPS {eps_cite}."
        ),
        as_of=dt.date(2027, 1, 25),
        model="fake",
    )
    assert res.status == "saved", res.failures

    # Prebrief skill documents the snapshot evidence keys and drops removed legacy keys.
    skill_text = loop.skill("prebrief")
    for key in ("`standing_guidance`", "`calendar`", "`annual_consensus`"):
        assert key in skill_text, key
    for removed in ("`guidance_passages`", "`last_readout`"):
        assert removed not in skill_text, removed


def test_a_refused_brief_is_not_rewritten_on_unchanged_input(store: KernelStore) -> None:
    prompts: list[str] = []

    def writer(prompt: str, ticker: str) -> str:
        prompts.append(prompt)
        return "## What this quarter must show\n\nRevenue must top $1.2 billion."

    day = dt.date(2027, 1, 25)
    assert prebrief.write(store, "ACME", writer, as_of=day, model="fake").status == "refused"
    again = prebrief.write(store, "ACME", writer, as_of=day, model="fake")
    assert again.status == "refused_unchanged" and len(prompts) == 2
    (run,) = store.runs(prebrief.KIND)
    assert json.loads(run["detail_json"])["failures"][0]["reason"] == "uncited_figure"


def test_historical_prebrief_bundle_respects_as_of_and_caps_future_history(
    store: KernelStore,
) -> None:
    store.begin()
    store.insert_rows(
        "documents",
        [
            {
                "id": 3,
                "issuer_id": 1,
                "kind": "ir_transcript",
                "sha256": "d" * 64,
                "period_end": "2026-09-30",
                "filed_at": "2026-10-30T00:00:00+00:00",
            },
            {
                "id": 4,
                "issuer_id": 1,
                "kind": "ir_transcript",
                "sha256": "e" * 64,
                "period_end": "2026-12-31",
                "filed_at": "2027-01-30T00:00:00+00:00",
            },
        ],
    )
    store.insert_rows(
        "passages",
        [
            {
                "id": 2,
                "document_id": 3,
                "kind": "turn",
                "speaker": "CEO",
                "locator_json": "{}",
                "text": "Demand momentum remains confident heading into Q4.",
            },
            {
                "id": 3,
                "document_id": 4,
                "kind": "turn",
                "speaker": "CEO",
                "locator_json": "{}",
                "text": "Future Q4 call guidance and demand headwind.",
            },
        ],
    )
    store.index_passages()
    store.insert_one(
        "facts",
        {
            "issuer_id": 1,
            "metric_key": "fin:revenue",
            "period_end": "2026-12-31",
            "period_type": "Q4",
            "value": 1.5e9,
            "unit": "USD",
            "currency": "USD",
            "kind": "reported",
            "status": "admitted",
            "document_id": 4,
        },
    )
    store.add_series(
        [
            {
                "series_key": "price:ACME",
                "ticker": "ACME",
                "kind": "price",
                "observed_on": "2026-10-20",
                "value": 100.0,
                "unit": "USD",
                "currency": "USD",
                "publisher": "test",
                "detail_json": None,
                "captured_at": "2026-10-20T00:00:00+00:00",
                "supersedes_id": None,
            },
            {
                "series_key": "price:ACME",
                "ticker": "ACME",
                "kind": "price",
                "observed_on": "2026-12-15",
                "value": 180.0,
                "unit": "USD",
                "currency": "USD",
                "publisher": "test",
                "detail_json": None,
                "captured_at": "2026-12-15T00:00:00+00:00",
                "supersedes_id": None,
            },
        ]
    )
    store.commit()
    plan = prebrief.Schedule("ACME", "2026-12-31", "2026-09-30", "", "2026-10-28", "2026-10-25")
    b = prebrief.bundle(store, plan, dt.date(2026, 10, 25))
    assert b["valuation"]["price"]["value"] == 100.0
    assert all(h["period_end"] <= "2026-09-30" for h in b["history"])
    assert [c["period_end"] for c in b["call_tone"]] == ["2026-09-30"]


def test_consensus_rows_carry_the_provider_s_publisher() -> None:
    rows = market.consensus_rows(
        "ACME",
        {"eps": [{"period": "0y", "avg": 5.0, "currency": "USD"}]},
        {"0y": "2026-12-31"},
        "2026-11-01",
        "2026-11-01T00:00:00+00:00",
        publisher="street_feed",
    )
    assert [r["publisher"] for r in rows] == ["street_feed"]


@pytest.mark.usefixtures("semiannual_issuer")
def test_a_semi_annual_reporter_s_next_period_is_the_next_half(store: KernelStore) -> None:
    store.begin()
    issuer_id = store.ensure_issuer("9999.HK")
    store.insert_one(
        "documents",
        {"issuer_id": issuer_id, "kind": "sec_earnings_filing", "period_end": "2026-06-30"},
    )
    store.commit()
    assert prebrief.quarters(store, "9999.HK") == ("2026-06-30", "2026-12-31", "2025-12-31")
    assert prebrief.quarters(store, "ACME") == ("2026-09-30", "2026-12-31", "2025-12-31")


def test_non_sec_ir_release_and_yahoo_estimated_schedule(store: KernelStore) -> None:
    """M-61: non-SEC issuers schedule pre-briefs from ir_press_release and fall back cleanly
    to a labelled Yahoo estimated earnings date when no year-ago filing exists."""
    store.begin()
    lvmh = store.ensure_issuer("LVMUY")
    store.insert_rows(
        "documents",
        [
            {
                "issuer_id": lvmh,
                "kind": "ir_press_release",
                "period_end": "2025-12-31",
                "filed_at": "2026-01-28T17:00:00+00:00",
            },
            {
                "issuer_id": lvmh,
                "kind": "ir_press_release",
                "period_end": "2026-09-30",
                "filed_at": "2026-10-15T17:00:00+00:00",
            },
        ],
    )
    ntd = store.ensure_issuer("NTDOY")
    store.insert_one(
        "documents",
        {
            "issuer_id": ntd,
            "kind": "ir_press_release",
            "period_end": "2026-09-30",
            "filed_at": "2026-11-05T07:00:00+00:00",
        },
    )
    store.add_series(
        [
            {
                "series_key": "multiples:NTDOY",
                "ticker": "NTDOY",
                "kind": "valuation",
                "observed_on": "2026-12-01",
                "value": 20.0,
                "unit": "ratio",
                "currency": "USD",
                "publisher": "yahoo",
                "detail_json": json.dumps({"earnings_date": "2027-02-04"}),
                "captured_at": "2026-12-01T00:00:00+00:00",
                "supersedes_id": None,
            }
        ]
    )
    store.commit()
    plan_lvmh = prebrief.schedule(store, "LVMUY")
    assert plan_lvmh is not None
    assert (plan_lvmh.period_end, plan_lvmh.expected_print) == ("2026-12-31", "2027-01-27")
    assert prebrief.printed(store, plan_lvmh) is False

    plan_ntd = prebrief.schedule(store, "NTDOY")
    assert plan_ntd is not None
    assert (plan_ntd.expected_print, plan_ntd.year_ago_accepted) == (
        "2027-02-04",
        "yahoo_estimated",
    )


@pytest.mark.usefixtures("semiannual_issuer")
def test_backfilled_fetch_date_rejected_and_annual_report_fallback_works(
    store: KernelStore,
) -> None:
    """Late backfilled fetched_at (>150d past period_end) is ignored; SEC annual report
    filing date schedules issuers lacking a separate year-ago earnings filing (BN/FNV)."""
    store.begin()
    hk = store.ensure_issuer("9999.HK")
    store.insert_rows(
        "documents",
        [
            {
                "issuer_id": hk,
                "kind": "ir_press_release",
                "period_end": "2025-12-31",
                "filed_at": None,
                "fetched_at": "2026-12-03T04:32:31+00:00",  # 337d late backfill
            },
            {
                "issuer_id": hk,
                "kind": "ir_press_release",
                "period_end": "2026-06-30",
                "filed_at": None,
                "fetched_at": "2026-12-03T04:32:52+00:00",
            },
        ],
    )
    bn = store.ensure_issuer("BN")
    store.insert_rows(
        "documents",
        [
            {
                "issuer_id": bn,
                "kind": "sec_annual_report",
                "period_end": "2025-12-31",
                "filed_at": "2026-03-17T23:34:10+00:00",
            },
            {
                "issuer_id": bn,
                "kind": "sec_earnings_filing",
                "period_end": "2026-09-30",
                "filed_at": "2026-11-16T22:15:17+00:00",
            },
        ],
    )
    store.commit()
    assert prebrief.schedule(store, "9999.HK") is None
    plan_bn = prebrief.schedule(store, "BN")
    assert plan_bn is not None
    assert (plan_bn.period_end, plan_bn.expected_print) == ("2026-12-31", "2027-03-16")


def test_prebrief_omits_earlier_quarter_red_team_and_keeps_current_cycle(
    store: KernelStore,
) -> None:
    """M-75: pre-brief bundles include current-cycle red-team questions and non-red-team owner
    questions, omit earlier-quarter unanswered red-team items, and record earlier_red_team_count."""
    store.begin()
    store.insert_rows(
        "journal",
        [
            {
                "issuer_id": 1,
                "kind": "question",
                "status": "open",
                "body": "Stale Q2 red-team challenge",
                "detail_json": json.dumps({"source": "red_team", "month": "2026-08"}),
                "created_at": "2026-08-15T00:00:00+00:00",
            },
            {
                "issuer_id": 1,
                "kind": "question",
                "status": "open",
                "body": "Current-cycle red-team challenge",
                "detail_json": json.dumps({"source": "red_team", "month": "2026-11"}),
                "created_at": "2026-11-10T00:00:00+00:00",
            },
            {
                "issuer_id": 1,
                "kind": "question",
                "status": "open",
                "body": "Owner personal question",
                "detail_json": "{}",
                "created_at": "2026-07-01T00:00:00+00:00",
            },
        ],
    )
    store.commit()
    plan = prebrief.schedule(store, "ACME")
    assert plan is not None
    b = prebrief.bundle(store, plan, dt.date(2027, 1, 25))
    bodies = {item["body"] for item in b["owner_open_items"]}
    assert "Stale Q2 red-team challenge" not in bodies
    assert {"Current-cycle red-team challenge", "Owner personal question"} <= bodies
    assert b["earlier_red_team_count"] == 1
    # Stale red-team item stays open in journal
    assert len(store.journal(issuer_id=1, status="open")) == 3


def test_bundle_caps_evidence_at_release_cutoff_to_prevent_c5_leakage(store: KernelStore) -> None:
    plan = prebrief.schedule(store, "ACME")
    assert plan is not None
    store.begin()
    # Suppose the upcoming quarter's earnings release was already filed on 2027-02-01
    store.insert_one(
        "documents",
        {
            "issuer_id": 1,
            "kind": "sec_earnings_filing",
            "period_end": plan.period_end,
            "filed_at": "2027-02-01T21:00:00+00:00",
            "fetched_at": "2027-02-01T21:05:00+00:00",
            "url": "https://example.invalid/release",
            "bytes_status": "copied",
            "sha256": "deadbeef" * 8,
        },
    )
    # Post-release consensus row dated 2027-02-05 should NOT be picked up when as_of is 2027-02-10
    store.insert_rows(
        "series",
        [
            {
                "ticker": "ACME",
                "kind": "consensus",
                "series_key": f"consensus:ACME:eps_q:{plan.period_end}",
                "observed_on": "2027-01-25",
                "value": 2.10,
                "unit": "per_share",
                "currency": "USD",
                "publisher": "yahoo_finance",
                "detail_json": "{}",
                "captured_at": "2027-01-25T00:00:00+00:00",
                "supersedes_id": None,
            },
            {
                "ticker": "ACME",
                "kind": "consensus",
                "series_key": f"consensus:ACME:eps_q:{plan.period_end}",
                "observed_on": "2027-02-05",
                "value": 2.95,
                "unit": "per_share",
                "currency": "USD",
                "publisher": "yahoo_finance",
                "detail_json": "{}",
                "captured_at": "2027-02-05T00:00:00+00:00",
                "supersedes_id": None,
            },
        ],
    )
    store.commit()
    b = prebrief.bundle(store, plan, dt.date(2027, 2, 10))
    eps_rows = [c for c in b["consensus"] if c["measure"] == "eps"]
    assert len(eps_rows) == 1
    assert eps_rows[0]["observed_on"] == "2027-01-25" and eps_rows[0]["value"] == 2.10


def test_prebrief_write_uses_same_capped_priced_day_for_valuation_and_drivers(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0 C2/C5 fix: prebrief.write() passes the exact same pre-release priced_day to
    valuation.section() AND loop.assembled(..., as_of=priced_day) on both draft and revision."""
    plan = prebrief.schedule(store, "ACME")
    assert plan is not None
    # Simulate a pre-release price on 2026-11-25 and a later price on 2026-12-15.
    store.begin()
    store.add_series(
        [
            {
                "series_key": "price:ACME",
                "ticker": "ACME",
                "kind": "price",
                "observed_on": "2026-11-25",
                "value": 100.0,
                "unit": "USD",
                "currency": "USD",
                "publisher": "test",
                "detail_json": None,
                "captured_at": "2026-11-25T00:00:00+00:00",
                "supersedes_id": None,
            },
            {
                "series_key": "price:ACME",
                "ticker": "ACME",
                "kind": "price",
                "observed_on": "2026-12-15",
                "value": 180.0,
                "unit": "USD",
                "currency": "USD",
                "publisher": "test",
                "detail_json": None,
                "captured_at": "2026-12-15T00:00:00+00:00",
                "supersedes_id": None,
            },
            {
                "series_key": "consensus:ACME:eps:2027-12-31",
                "ticker": "ACME",
                "kind": "consensus",
                "period_end": "2027-12-31",
                "observed_on": "2026-11-25",
                "value": 5.0,
                "unit": "per_share",
                "currency": "USD",
                "publisher": "test",
                "detail_json": None,
                "captured_at": "2026-11-25T00:00:00+00:00",
                "supersedes_id": None,
            },
        ]
    )
    store.commit()
    seen_val: list[dt.date] = []
    seen_asm: list[dt.date | None] = []
    real_section = prebrief.valuation.section
    real_assembled = prebrief.loop.assembled

    def spy_section(
        s: KernelStore, ticker: str, period_end: str, day: dt.date, *args: object, **kwargs: object
    ) -> str:
        seen_val.append(day)
        return real_section(s, ticker, period_end, day)

    def spy_assembled(
        s: KernelStore,
        ticker: str,
        period_end: str,
        text: str,
        priced: str,
        *,
        as_of: dt.date | None = None,
    ) -> str:
        seen_asm.append(as_of)
        return real_assembled(s, ticker, period_end, text, priced, as_of=as_of)

    monkeypatch.setattr(prebrief.valuation, "section", spy_section)
    monkeypatch.setattr(prebrief.loop, "assembled", spy_assembled)

    # Pretend a release cutoff exists at 2026-11-26 (so capped_as_of = 2026-11-25, after Q3's
    # 2026-10-29 filing) while printed() returns False so write() proceeds as if pre-release.
    def fake_cutoff(_s: KernelStore, _i: int, _p: str) -> dt.date:
        return dt.date(2026, 11, 26)

    monkeypatch.setattr(prebrief, "_release_cutoff", fake_cutoff)

    attempts = 0

    def writer(_prompt: str, _ticker: str) -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return "## What this quarter must show\n\nRevenue must top $1.2 billion."
        return "## What this quarter must show\n\nRevenue was $1.2 billion last quarter [f:1]."

    res = prebrief.write(
        store, "ACME", writer, as_of=dt.date(2026, 12, 20), model="fake", window=False
    )
    assert res.status == "saved" and res.revisions == 1
    assert seen_val == [dt.date(2026, 11, 25)]
    assert seen_asm == [dt.date(2026, 11, 25), dt.date(2026, 11, 25)]
    saved = store.artifact_by_id(res.artifact_id or 0)
    assert saved is not None
    body_md = str(saved["body_md"])
    assert "Valuation as of 2026-11-25" in body_md
    assert "100.00 USD (price of 2026-11-25)" in body_md
    assert "180.00" not in body_md and "2026-12-15" not in body_md


def test_prebrief_force_replacement_does_not_consume_refresh_budget(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kernel import valuation

    def _no_val(*_args: object, **_kwargs: object) -> str:
        return "## Valuation\n\nNone."

    monkeypatch.setattr(valuation, "section", _no_val)
    plan = prebrief.schedule(store, "ACME")
    assert plan is not None
    early = dt.date.fromisoformat(plan.due)
    near_print = dt.date.fromisoformat(plan.expected_print) - dt.timedelta(days=1)
    calls = 0

    def writer(_prompt: str, _ticker: str) -> str:
        nonlocal calls
        calls += 1
        return "## What this quarter must show\n\nRevenue must hold steady."

    # 1. Legacy model writes initial brief
    first = prebrief.write(store, "ACME", writer, as_of=early, model="claude-opus-5-6")
    assert first.status == "saved" and calls == 1
    # 2. Forced replacement under new model writes a replacement and stays idempotent
    forced = prebrief.write(
        store, "ACME", writer, as_of=early, model="gemini-4-neon-high", window=False, force=True
    )
    assert forced.status == "saved" and forced.artifact_id != first.artifact_id and calls == 2
    normal = prebrief.write(store, "ACME", writer, as_of=early, model="gemini-4-neon-high")
    assert normal.status == "reused" and normal.artifact_id == forced.artifact_id and calls == 2
    # 3. New standing guidance arrives inside REFRESH_DAYS -> normal refresh still runs
    store.begin()
    store.insert_rows(
        "guidance",
        [
            {
                "issuer_id": 1,
                "document_id": 2,
                "passage_id": 1,
                "fact_id": 1,
                "metric_key": "fin:revenue",
                "segment_dim": "",
                "made_period_end": "2026-09-30",
                "made_at": "2026-10-29",
                "target_period_end": "2026-12-31",
                "target_span": "quarter",
                "comparator": "eq",
                "low": 1.5e9,
                "high": None,
                "unit": "USD",
                "currency": "USD",
                "accounting_basis": "gaap",
                "fx_basis": "reported",
                "speaker": "CFO",
                "quote": "Updated outlook: fourth-quarter revenue expected at $1.5 billion.",
                "status": "active",
                "created_at": "2027-01-27T00:00:00Z",
            }
        ],
    )
    store.commit()
    refreshed = prebrief.write(store, "ACME", writer, as_of=near_print, model="gemini-4-neon-high")
    assert (
        refreshed.status == "saved" and refreshed.artifact_id != forced.artifact_id and calls == 3
    )
