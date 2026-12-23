"""Management commitments: admitted only when the source supports them; judged in code."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from kernel import commitments, loop, prebrief
from kernel.store import KernelStore

GUIDE = "For the fourth quarter we expect revenue between $1.3 billion and $1.4 billion."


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
                "period_end": "2026-09-30",
            }
        ],
    )
    kernel.insert_rows(
        "passages",
        [
            {
                "id": 1,
                "document_id": 1,
                "kind": "transcript_turn",
                "speaker": "CFO",
                "locator_json": "{}",
                "text": GUIDE,
            }
        ],
    )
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
                "kind": "reported",
                "status": "admitted",
                "document_id": 1,
            }
        ],
    )
    kernel.commit()
    yield kernel
    kernel.close()


def _claim(**overrides: object) -> dict[str, object]:
    return {
        "passage_id": 1,
        "quote": "we expect revenue between $1.3 billion and $1.4 billion",
        "metric": "fin:revenue",
        "comparator": "range",
        "low": 1.3e9,
        "high": 1.4e9,
        "unit": "USD",
        "target_period_end": "2026-12-31",
    } | overrides


def test_extract_admits_only_supported_claims_once(store: KernelStore) -> None:
    raw = [
        _claim(),
        _claim(quote="we expect revenue of $2 billion"),  # not the passage's words
        _claim(low=1.5e9),  # a number the quote does not hold
        _claim(metric="fin:made_up"),
        _claim(target_period_end="2026-09-30"),  # not forward-looking
        _claim(comparator="range", high=None),
    ]
    calls: list[str] = []

    def writer(prompt: str) -> str:
        calls.append(prompt)
        return "```json\n" + json.dumps(raw) + "\n```"

    done = commitments.extract(store, "ACME", "2026-09-30", writer, model="fake")
    assert done["status"] == "extracted" and done["admitted"] == 1
    assert done["rejected"] == {
        "quote_not_in_passage": 1,
        "number_not_in_quote": 1,
        "unknown_metric": 1,
        "not_forward_looking": 1,
        "bad_comparator": 1,
    }
    again = commitments.extract(store, "ACME", "2026-09-30", writer, model="fake")
    assert again["status"] == "reused" and len(calls) == 1
    (claim,) = commitments.claims(store, "ACME")
    assert (claim.metric_key, claim.made, claim.target) == (
        "fin:revenue",
        "2026-09-30",
        "2026-12-31",
    )
    assert (claim.low, claim.high, claim.speaker) == (1.3e9, 1.4e9, "CFO")
    assert commitments.judge(store, "ACME", "2026-12-31")[0].status == "cannot_judge"
    assert [c["cite"] for c in commitments.open_claims(store, "ACME", "2026-12-31")] == [
        f"[f:{claim.fact_id}]"
    ]

    store.begin()
    store.insert_rows(
        "facts",
        [
            {
                "issuer_id": 1,
                "metric_key": "fin:revenue",
                "period_end": "2026-12-31",
                "period_type": "Q4",
                "value": 1.35e9,
                "unit": "USD",
                "kind": "reported",
                "status": "admitted",
            }
        ],
    )
    store.commit()
    (outcome,) = commitments.judge(store, "ACME", "2026-12-31")
    assert (outcome.status, outcome.reported) == ("met", 1.35e9)
    bundle = loop.evidence(store, "ACME", "2026-12-31")
    assert bundle["claims_due"][0]["outcome"] == "met"
    assert "claims_due" not in loop.evidence(store, "ACME", "2026-09-30")  # hash unchanged
    plan = prebrief.Schedule("ACME", "2026-12-31", "2026-09-30", "x", "2027-01-28", "2027-01-25")
    day = dt.date(2027, 1, 25)
    assert prebrief.bundle(store, plan, day)["open_claims"][0]["quote"].startswith("we")


@pytest.mark.parametrize(
    ("comparator", "low", "high", "reported", "status"),
    [
        ("ge", 10.0, None, 10.0, "met"),
        ("ge", 10.0, None, 11.0, "beat"),
        ("ge", 10.0, None, 9.9, "missed"),
        ("gt", 10.0, None, 10.0, "missed"),
        ("le", 10.0, None, 9.5, "met"),
        ("le", 10.0, None, 8.9, "beat"),
        ("lt", 10.0, None, 10.0, "missed"),
        ("eq", 100.0, None, 104.0, "met"),
        ("eq", 100.0, None, 106.0, "missed"),
        ("range", 1.3, 1.4, 1.35, "met"),
        ("range", 1.3, 1.4, 1.2, "below_range"),
        ("range", 1.3, 1.4, 1.6, "above_range"),
    ],
)
def test_judging_keeps_legacy_say_do_semantics(
    comparator: str, low: float, high: float | None, reported: float, status: str
) -> None:
    claim = commitments.Claim(1, "m", "q", "t", comparator, low, high, None, "", None)
    assert commitments.judge_value(claim, reported) == status


def _claim_fact(
    issuer_id: int,
    metric: str,
    target: str,
    made: str,
    comparator: str,
    low: float,
    unit: str,
    *,
    span: str = "quarter",
    formula: str | None = None,
    legacy: dict[str, object] | None = None,
) -> dict[str, object]:
    """A stored claim fact, as extraction (or the K8 carry from legacy) wrote it."""
    bounds = {"comparator": comparator, "low": low, "high": None, "formula": formula}
    bounds |= {"span": span} | ({"legacy": legacy} if legacy else {})
    return {
        "issuer_id": issuer_id,
        "metric_key": "claim:" + metric,
        "period_end": target,
        "dims_json": json.dumps({"made": made, "span": span}),
        "value": low,
        "text_value": json.dumps(bounds, sort_keys=True),
        "unit": unit,
        "excerpt": "Guidance quote.",
        "speaker": "CFO",
        "kind": "management_claim",
        "status": "admitted",
    }


def _claim_metrics(store: KernelStore, *metrics: str) -> None:
    store.ensure_metrics(
        [{"key": "claim:" + m, "family": "kpi", "label": "guidance"} for m in metrics]
    )


def test_a_carried_legacy_outcome_judges_a_claim_with_no_reported_figure(
    store: KernelStore,
) -> None:
    store.begin()
    _claim_metrics(store, "legacy:ACME:widgets_shipped")
    carried: dict[str, object] = {"outcome": "beat", "realized": 6e6, "kpi_name": "Widgets"}
    store.insert_rows(
        "facts",
        [
            _claim_fact(
                1, "legacy:ACME:widgets_shipped", "2025-12-31", "2025-06-30", "ge", 5e6,
                "count", legacy=carried,
            )
        ],
    )  # fmt: skip
    store.commit()
    (old,) = commitments.judge(store, "ACME", "2025-12-31")
    assert (old.claim.metric_key, old.claim.low) == ("legacy:ACME:widgets_shipped", 5e6)
    assert (old.status, old.reported, old.reason) == (
        "beat",
        6e6,
        "legacy outcome (say-do matcher)",
    )


def test_a_claim_is_judged_only_on_its_span_and_unit(store: KernelStore) -> None:
    def claim(fact_id: int, unit: str, span: str) -> dict[str, object]:
        bounds = {"comparator": "ge", "low": 1.0e9, "high": None, "span": span}
        return {
            "id": fact_id,
            "issuer_id": 1,
            "metric_key": "claim:fin:revenue",
            "period_end": "2026-09-30",
            "dims_json": json.dumps({"made": f"2026-0{fact_id}-30", "span": span}),
            "value": 1.0e9,
            "text_value": json.dumps(bounds),
            "unit": unit,
            "kind": "management_claim",
            "status": "admitted",
        }

    store.begin()
    store.ensure_metrics([{"key": "claim:fin:revenue", "family": "kpi", "label": "guidance"}])
    store.insert_rows(
        "facts", [claim(4, "USD", "quarter"), claim(5, "TWD", "quarter"), claim(6, "USD", "year")]
    )
    store.commit()
    outcomes = {o.claim.fact_id: o for o in commitments.judge(store, "ACME", "2026-09-30")}
    assert (outcomes[4].status, outcomes[4].reported) == ("beat", 1.2e9)  # 20% over
    assert (outcomes[5].status, outcomes[5].reason) == (
        "cannot_judge",
        "guided in TWD, reported in USD",
    )
    assert outcomes[6].reason == "no reported year figure for the period"


def test_judge_handles_outflows_dimensioned_metrics_calc_inputs_and_unscaled_guard(
    tmp_path: Path,
) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    try:
        store.begin()
        goog_id = store.ensure_issuer("GOOGL")
        veev_id = store.ensure_issuer("VEEV")
        amzn_id = store.ensure_issuer("AMZN")
        tsm_id = store.ensure_issuer("TSM")
        aws_yoy = "calc:yoy:kpi:AMZN:aws_net_sales"
        segment = "segment:revenue[product=Subscription And Circulation]"
        _claim_metrics(store, "fin:capital_expenditure", segment, aws_yoy, "fin:revenue")
        store.insert_rows(
            "facts",
            [
                _claim_fact(
                    goog_id, "fin:capital_expenditure", "2026-12-31", "2025-12-31", "ge", 195e9,
                    "USD", span="year",
                ),
                _claim_fact(veev_id, segment, "2025-07-31", "2025-04-30", "eq", 571e6, "USD"),
                _claim_fact(
                    amzn_id, aws_yoy, "2025-12-31", "2025-09-30", "ge", 20.0, "percent",
                    formula="yoy@1:kpi:AMZN:aws_net_sales",
                ),
                _claim_fact(amzn_id, "fin:revenue", "2025-12-31", "2025-09-30", "ge", 240.0, "actual"),
                _claim_fact(tsm_id, "fin:revenue", "2025-12-31", "2025-09-30", "ge", 32.2e9, "USD"),
            ],
        )  # fmt: skip
        store.ensure_metrics(
            [
                {"key": "fin:capital_expenditure", "family": "financial", "label": "capex"},
                {"key": "fin:revenue", "family": "financial", "label": "revenue"},
                {"key": "segment:revenue", "family": "financial", "label": "segment revenue"},
                {
                    "key": "kpi:AMZN:aws_net_sales",
                    "issuer_id": amzn_id,
                    "family": "kpi",
                    "label": "AWS net sales",
                },
            ]
        )
        store.insert_rows(
            "facts",
            [
                {
                    "issuer_id": goog_id,
                    "metric_key": "fin:capital_expenditure",
                    "period_end": "2026-12-31",
                    "period_type": "FY",
                    "dims_json": "{}",
                    "value": -200e9,
                    "unit": "USD",
                    "currency": "USD",
                    "kind": "reported",
                    "status": "admitted",
                },
                {
                    "issuer_id": veev_id,
                    "metric_key": "segment:revenue",
                    "period_end": "2025-07-31",
                    "period_type": "Q2",
                    "dims_json": json.dumps({"product": "Subscription And Circulation"}),
                    "value": 575e6,
                    "unit": "USD",
                    "currency": "USD",
                    "kind": "reported",
                    "status": "admitted",
                },
                {
                    "issuer_id": amzn_id,
                    "metric_key": "kpi:AMZN:aws_net_sales",
                    "period_end": "2024-12-31",
                    "period_type": "Q4",
                    "dims_json": "{}",
                    "value": 25e9,
                    "unit": "USD",
                    "currency": "USD",
                    "kind": "reported",
                    "status": "admitted",
                },
                {
                    "issuer_id": amzn_id,
                    "metric_key": "kpi:AMZN:aws_net_sales",
                    "period_end": "2025-12-31",
                    "period_type": "Q4",
                    "dims_json": "{}",
                    "value": 31e9,
                    "unit": "USD",
                    "currency": "USD",
                    "kind": "reported",
                    "status": "admitted",
                },
                {
                    "issuer_id": amzn_id,
                    "metric_key": "fin:revenue",
                    "period_end": "2025-12-31",
                    "period_type": "Q4",
                    "dims_json": "{}",
                    "value": 245e9,
                    "unit": "USD",
                    "currency": "USD",
                    "kind": "reported",
                    "status": "admitted",
                },
                {
                    "issuer_id": tsm_id,
                    "metric_key": "fin:revenue",
                    "period_end": "2025-12-31",
                    "period_type": "Q4",
                    "dims_json": "{}",
                    "value": 1000e9,
                    "unit": "TWD",
                    "currency": "TWD",
                    "kind": "reported",
                    "status": "admitted",
                },
            ],
        )
        store.commit()

        (goog_out,) = commitments.judge(store, "GOOGL", "2026-12-31")
        assert (goog_out.status, goog_out.reported) == ("met", 200e9)

        (veev_out,) = commitments.judge(store, "VEEV", "2025-07-31")
        assert (veev_out.status, veev_out.reported) == ("met", 575e6)

        amzn_out = {o.claim.metric_key: o for o in commitments.judge(store, "AMZN", "2025-12-31")}
        assert amzn_out["calc:yoy:kpi:AMZN:aws_net_sales"].status == "beat"
        assert amzn_out["calc:yoy:kpi:AMZN:aws_net_sales"].reported == pytest.approx(24.0)
        assert amzn_out["fin:revenue"].status == "cannot_judge"
        assert amzn_out["fin:revenue"].reason == "guided in actual, reported in USD"

        (tsm_out,) = commitments.judge(store, "TSM", "2025-12-31")
        assert (tsm_out.status, tsm_out.reason) == (
            "cannot_judge",
            "guided in USD, reported in TWD",
        )
    finally:
        store.close()


def test_a_long_carried_passage_shows_only_the_sentences_that_state_the_claim() -> None:
    def shown(low: float, high: float | None, said: str, metric: str = "revenue_growth") -> str:
        filler = "We thank everyone who joined the call today. " * 20
        claim = commitments.Claim(1, metric, "2026-06-30", "2026-09-30", "between", low, high,
                                  "actual", f"{filler}{said} {filler}", None)  # fmt: skip
        return commitments.stating(claim)

    revenue = "We expect revenue of $9 billion to $9.6 billion next quarter."
    assert shown(9000.0, 9600.0, revenue) == revenue  # stored in millions
    assert shown(9.6e9, None, revenue) == revenue
    assert shown(9.6, None, "Capex rose to $19.6 billion and 9.65 points.") == ""
    assert shown(1250.0, None, "We will add 1,250.0 stores.") == "We will add 1,250.0 stores."
    assert shown(0.07, None, "The dividend is $.07 a share. At 12m 5s we resume.") == (
        "The dividend is $.07 a share."
    )
    assert shown(12.0, None, "Room nights grew 12%. Revenue growth will be 12%.").startswith(
        "Revenue growth will be 12%."  # the claim's own metric first
    )
    short = commitments.Claim(1, "m", "a", "b", "at_least", 5.0, None, "percent", "As said.", None)
    assert commitments.stating(short) == "As said."
