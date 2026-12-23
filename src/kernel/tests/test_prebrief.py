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
    assert (
        "no consensus estimate for this quarter" in prompts[0]
        and "What to verify next quarter" in prompts[0]
    )
    assert "$1.3 and $1.4 billion" in prompts[0]  # guidance passages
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


def test_the_owner_s_bogeys_sit_beside_consensus_and_never_pass_for_it(
    store: KernelStore,
) -> None:
    plan = prebrief.schedule(store, "ACME")
    assert plan is not None
    day = dt.date(2027, 1, 25)
    before = prebrief.bundle(store, plan, day)
    assert "buy_side_bogeys" not in before  # absent, so a brief's input hash does not move
    eps = market.set_bogey(
        store, "ACME", "eps", plan.period_end, 1.31, on="2027-01-20", currency="USD"
    )
    market.set_bogey(store, "ACME", "revenue", plan.period_end, 1.4e9, on="2027-01-20", note="desk")
    rev = market.set_bogey(store, "ACME", "revenue", plan.period_end, 1.42e9, on="2027-01-21")
    market.set_bogey(store, "ACME", "eps", plan.period_end, 9.9, on="2027-01-26")  # after ``day``
    after = prebrief.bundle(store, plan, day)
    assert [
        (b["measure"], b["value"], b["cite"], b["publisher"]) for b in after["buy_side_bogeys"]
    ] == [
        ("bogey_eps", 1.31, f"[s:{eps}]", "owner"),
        ("bogey_revenue", 1.42e9, f"[s:{rev}]", "owner"),
    ]
    assert {b["class"] for b in after["buy_side_bogeys"]} == {market.BOGEY_CLASS}
    assert after["consensus"] == [] and prebrief.NO_CONSENSUS in after["gaps"]
    assert store.series_keys("ACME", "consensus") == [
        f"consensus:ACME:bogey_eps_q:{plan.period_end}",
        f"consensus:ACME:bogey_rev_q:{plan.period_end}",
    ]


def test_a_bogey_does_not_age_the_street_estimates(store: KernelStore) -> None:
    rows = market.consensus_rows(
        "ACME",
        {"eps": [{"period": "0y", "avg": 5.0, "currency": "USD"}]},
        {"0y": "2026-12-31"},
        "2026-11-01",
        "2026-11-01T00:00:00+00:00",
        publisher="street_feed",
    )
    assert [r["publisher"] for r in rows] == ["street_feed"]
    store.add_series(rows)
    market.set_bogey(store, "ACME", "eps", "2026-12-31", 1.3, on="2026-12-15")
    assert set(market.current_consensus(store, "ACME", "eps", "2026-12-20")) == {"2026-12-31"}
    with pytest.raises(ValueError, match="measure"):
        market.set_bogey(store, "ACME", "ebitda", "2026-12-31", 1.0, on="2026-12-15")
    with pytest.raises(ValueError, match="finite"):
        market.set_bogey(store, "ACME", "eps", "2026-12-31", float("nan"), on="2026-12-15")


def test_a_semi_annual_reporter_s_next_period_is_the_next_half(store: KernelStore) -> None:
    store.begin()
    issuer_id = store.ensure_issuer("1548.HK")
    store.insert_one(
        "documents",
        {"issuer_id": issuer_id, "kind": "sec_earnings_filing", "period_end": "2026-06-30"},
    )
    store.commit()
    assert prebrief.quarters(store, "1548.HK") == ("2026-06-30", "2026-12-31", "2025-12-31")
    assert prebrief.quarters(store, "ACME") == ("2026-09-30", "2026-12-31", "2025-12-31")
