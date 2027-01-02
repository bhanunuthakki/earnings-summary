"""Management commitments: admitted only when the source supports them; judged in code."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from kernel import (
    artifacts,
    commitments,
    facts,
    issuers,
    loop,
    passages,
    prebrief,
    reader,
    sweep,
    thesis,
)
from kernel.store import KernelStore

GUIDE = "For the fourth quarter we expect revenue between $1.3 billion and $1.4 billion."

GAAP, ADJUSTED = "gaap", "non_gaap"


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
        "measure": "revenue",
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


def _fact(metric: str, end: str, kind: str, value: float, unit: str = "USD") -> dict[str, object]:
    return {
        "issuer_id": 1,
        "metric_key": metric,
        "period_end": end,
        "period_type": kind,
        "dims_json": "{}",
        "value": value,
        "unit": unit,
        "kind": "reported",
        "status": "admitted",
    }


def _passage(store: KernelStore, passage_id: int, text: str, **more: object) -> None:
    row: dict[str, object] = {
        "id": passage_id,
        "document_id": 1,
        "kind": "transcript_turn",
        "speaker": "Jane Roe",
        "locator_json": "{}",
        "text": text,
    }
    store.begin()
    store.insert_rows("passages", [row | more])
    store.commit()


def _extract(store: KernelStore, *raw: dict[str, object]) -> dict[str, object]:
    return commitments.extract(
        store, "ACME", "2026-09-30", lambda _: json.dumps(list(raw)), model="fake"
    )


@pytest.fixture
def ruled(store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KernelStore:
    """ACME with two owner rules (active users, and their growth) and minor stored lines."""
    lines = {
        "fin:gross_profit": "gross profit",
        "fin:accounts_payable": "accounts payable",
        "fin:deferred_tax_assets": "deferred tax assets",
        "kpi:ACME:active_users": "Active users",
        "kpi:ACME:seats": "Paid seats",
        "kpi:ACME:trees_planted": "Trees planted",
    }
    store.begin()
    store.ensure_metrics(
        [
            {"key": k, "family": "kpi" if k[:3] == "kpi" else "financial", "label": label}
            | ({"issuer_id": 1} if k[:3] == "kpi" else {})
            for k, label in lines.items()
        ]
    )
    store.insert_rows("facts", [_fact(k, "2026-09-30", "Q3", 100.0) for k in lines])
    store.commit()
    seats = {"operation": "level", "name": "Paid seats"}
    rule = {"comparator": "lt", "consecutive_periods": 1, "narrative": "n"}
    (tmp_path / "ACME.json").write_text(
        json.dumps(
            {
                "break_rules": [
                    rule | {"rule_id": "users", "kpi_name": "Active users", "threshold": 90,
                            "unit": "count"},
                    rule | {"rule_id": "seats", "kpi_name": "Seat growth", "threshold": 5,
                            "unit": "percent",
                            "metric_expression": {"operation": "yoy_growth", "input": seats}},
                ]
            }
        )
    )  # fmt: skip
    monkeypatch.setattr(thesis, "DEFAULT_ROOT", tmp_path)
    return store


def test_targets_keep_core_lines_formulas_and_rule_metrics_only(ruled: KernelStore) -> None:
    keys = set(commitments.targets(ruled, 1, thesis.DEFAULT_ROOT))
    assert {"fin:revenue", "fin:gross_profit", "calc:revenue_yoy", "calc:fcf_margin"} <= keys
    assert {"kpi:ACME:active_users", "kpi:ACME:seats", "calc:yoy:kpi:ACME:seats"} <= keys
    assert not keys & {"fin:accounts_payable", "fin:deferred_tax_assets", "kpi:ACME:trees_planted"}
    assert "fin:net_income" not in keys  # the issuer reports none on file
    done = _extract(ruled, _claim(metric="fin:accounts_payable"))
    assert done["rejected"] == {"unknown_metric": 1}


def test_a_claim_on_a_rule_formula_is_judged_with_that_formula(ruled: KernelStore) -> None:
    said = "We expect paid seats to grow 12% next quarter."
    _passage(ruled, 2, said)
    raw = _claim(
        passage_id=2, quote=said, measure="paid seats", metric="calc:yoy:kpi:ACME:seats",
        comparator="ge", low=12.0,
        high=None, unit="percent",
    )  # fmt: skip
    assert _extract(ruled, raw)["admitted"] == 1
    ruled.begin()
    ruled.insert_rows(
        "facts",
        [
            _fact("kpi:ACME:seats", "2025-12-31", "Q4", 100.0, "count"),
            _fact("kpi:ACME:seats", "2026-12-31", "Q4", 112.5, "count"),
        ],
    )
    ruled.commit()
    (outcome,) = commitments.judge(ruled, "ACME", "2026-12-31")
    assert (outcome.status, outcome.reported) == ("met", pytest.approx(12.5))


def test_duplicate_claims_prefer_the_cfo_and_keep_both_spans(store: KernelStore) -> None:
    _passage(store, 2, GUIDE, speaker="John Doe", locator_json='{"speaker_title": "Treasurer"}')
    _passage(
        store, 3, GUIDE, locator_json='{"speaker_title": "Chief Financial Officer, Acme Company"}'
    )
    _passage(store, 4, "We expect revenue of at least $1.3 billion.")
    done = _extract(
        store,
        _claim(passage_id=2),
        _claim(passage_id=4, quote="revenue of at least $1.3 billion", comparator="ge", high=None),
        _claim(passage_id=3),
        _claim(passage_id=3, span="year"),  # another span is another claim
    )
    assert (done["admitted"], done["rejected"]) == (2, {"duplicate": 2})
    assert {(c.span, c.passage_id) for c in commitments.claims(store, "ACME")} == {
        ("quarter", 3),  # the CFO's words
        ("year", 3),
    }


def test_every_supported_claim_is_read_and_kept(store: KernelStore) -> None:
    many = [_claim(target_period_end=f"20{n}-12-31") for n in range(27, 40)]

    def writer(prompt: str) -> str:
        assert "List every" in prompt and "each metric, period, basis and figure" in prompt
        assert "at most 10" not in prompt and "most material first" not in prompt
        return json.dumps(many)

    done = commitments.extract(store, "ACME", "2026-09-30", writer, model="fake")
    assert (done["returned"], done["admitted"], done["rejected"]) == (13, 13, {})
    assert [c.target for c in commitments.claims(store, "ACME")] == [
        claim["target_period_end"] for claim in many
    ]


def test_company_claims_reject_partial_measures_and_record_why(store: KernelStore) -> None:
    whole = "our reported full-year consolidated net revenue attributable to Acme Devices"
    parts = [
        "semiconductor revenue",
        "Rivet revenue contribution",
        "revenue tailwind from FX",
        "Lending adjusted net revenue growth",
    ]
    store.ensure_metrics([{"key": "segment:revenue", "family": "financial", "label": "Revenue"}])
    for name in ("Semiconductor Solutions", "Lending", "Net Revenue Services"):
        row = _fact("segment:revenue", "2026-09-30", "Q3", 1e9)
        store.insert_one("facts", row | {"dims_json": json.dumps({"segment": name})})
    store.commit()
    raw: list[dict[str, object]] = []
    for i, measure in enumerate([whole, *parts], 1):
        dollars = i != 5
        metric = "fin:revenue" if dollars else "calc:revenue_yoy"
        figure = f"${i} billion" if dollars else f"{i}%"
        quote = f"We expect {measure} of {figure}."
        _passage(store, i + 1, quote)
        raw.append(
            _claim(passage_id=i + 1, quote=quote, measure=measure, metric=metric, comparator="eq",
                   low=i * (1e9 if dollars else 1), high=None, unit="USD" if dollars else "percent")
        )  # fmt: skip
    done = _extract(store, *raw, _claim(measure=None), _claim(measure="venue"))
    assert done["admitted"] == 1
    assert done["rejected"] == {
        "part_of_company": len(parts),
        "missing_measure": 1,
        "measure_not_in_passage": 1,
    }
    detail = json.loads(store.runs("commitments")[0]["detail_json"])
    assert [r["claim"]["measure"] for r in detail["refused"]] == [*parts, None, "venue"]
    (claim,) = commitments.claims(store, "ACME")
    assert claim.low == 1e9


def test_two_eps_bases_are_kept_and_judged_only_against_their_own_actuals(
    store: KernelStore,
) -> None:
    key, made, target = "fin:eps_diluted", "2026-09-30", "2026-12-31"
    store.ensure_metrics([{"key": key, "family": "financial", "label": "Diluted EPS"}])
    store.insert_one("facts", _fact(key, made, "Q3", 3.1) | {"basis": "GAAP"})
    store.commit()
    quote = "We expect GAAP diluted EPS of $2.1 to $2.4 and adjusted EPS of $7.2 to $7.8."
    _passage(store, 2, quote)
    gaap = _claim(
        passage_id=2, quote=quote, measure="GAAP diluted EPS", metric=key,
        low=2.1, high=2.4, basis=GAAP,
    )  # fmt: skip
    adjusted = gaap | {"measure": "adjusted EPS", "low": 7.2, "high": 7.8, "basis": ADJUSTED}
    reread = gaap | {"basis": None}
    done = _extract(store, reread, gaap, adjusted)
    assert (done["admitted"], done["rejected"]) == (2, {"duplicate": 1})
    assert {c.basis for c in commitments.claims(store, "ACME", every=True)} == {GAAP, ADJUSTED}

    earlier = _claim_fact(1, key, target, "2026-06-30", "range", 2.1, "USD")
    store.insert_one(
        "facts", earlier | {"text_value": '{"comparator":"range","low":2.1,"high":2.4}'}
    )
    store.commit()
    assert len(commitments.claims(store, "ACME", every=True)) == 3
    assert {c.basis for c in commitments.claims(store, "ACME")} == {GAAP, ADJUSTED}

    plan = prebrief.Schedule("ACME", target, made, "x", "2027-01-28", "2027-01-25")
    brief = prebrief.bundle(store, plan, dt.date(2027, 1, 25))
    assert {(c["basis"], c["low"]) for c in brief["open_claims"]} == {(GAAP, 2.1), (ADJUSTED, 7.2)}

    store.insert_one("facts", _fact(key, target, "Q4", 2.2) | {"basis": "GAAP"})
    store.commit()
    assert {
        o.claim.basis: (o.status, o.reported) for o in commitments.judge(store, "ACME", target)
    } == {GAAP: ("met", 2.2), ADJUSTED: ("cannot_judge", None)}
    due = loop.evidence(store, "ACME", target)["claims_due"]
    assert {c["basis"]: c["outcome"] for c in due} == {GAAP: "met", ADJUSTED: "cannot_judge"}


@pytest.mark.parametrize(
    ("key", "stated", "claimed", "status"),
    [
        ("fin:eps_diluted", None, GAAP, "met"),  # a release's line: statutory unless it says
        ("fin:eps_diluted", "IFRS", GAAP, "met"),
        ("fin:eps_diluted", None, ADJUSTED, "cannot_judge"),
        ("fin:eps_diluted", "Non-GAAP", ADJUSTED, "met"),
        ("fin:eps_diluted", "Non-GAAP", None, "cannot_judge"),
        ("kpi:ACME:adjusted_eps", None, ADJUSTED, "met"),  # the company's own definition
        ("kpi:ACME:adjusted_eps", "GAAP", ADJUSTED, "cannot_judge"),
    ],
)
def test_a_reported_figure_judges_only_guidance_on_its_basis(
    store: KernelStore, key: str, stated: str | None, claimed: str | None, status: str
) -> None:
    target = "2026-12-31"
    store.ensure_metrics(
        [{"key": k, "family": "financial", "label": "EPS"} for k in (key, f"claim:{key}")]
    )
    store.insert_one("facts", _fact(key, target, "Q4", 2.2) | {"basis": stated})
    claim = _claim_fact(1, key, target, "2026-09-30", "eq", 2.2, "USD") | {"basis": claimed}
    store.insert_one("facts", claim)
    store.commit()
    (outcome,) = commitments.judge(store, "ACME", target)
    assert outcome.status == status


def test_a_derived_actual_cannot_judge_guidance_on_another_basis(store: KernelStore) -> None:
    target = "2026-12-31"
    profits = "fin:operating_income"
    store.ensure_metrics([{"key": profits, "family": "financial", "label": "Operating income"}])
    store.insert_rows(
        "facts",
        [
            _fact(profits, target, "Q4", 40e6) | {"basis": "GAAP"},
            _fact("fin:revenue", target, "Q4", 200e6) | {"basis": "GAAP"},
        ],
    )
    store.commit()
    quote = "We expect GAAP operating margin of 20% and adjusted operating margin of 31%."
    _passage(store, 2, quote)
    gaap = _claim(
        passage_id=2, quote=quote, measure="GAAP operating margin", metric="calc:operating_margin",
        low=20.0, high=None, comparator="eq", unit="percent", basis=GAAP,
    )  # fmt: skip
    adjusted = gaap | {"measure": "adjusted operating margin", "low": 31.0, "basis": ADJUSTED}
    assert _extract(store, gaap, adjusted)["admitted"] == 2
    assert {
        o.claim.basis: (o.status, o.reported) for o in commitments.judge(store, "ACME", target)
    } == {GAAP: ("met", 20.0), ADJUSTED: ("cannot_judge", None)}


def test_fiscal_ends_are_in_the_prompt_and_quarter_end_aliases_snap_once(
    store: KernelStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exact = "2027-04-03"

    def calendar(_: str) -> dict[str, str]:
        return {exact: "2027-05-01"}

    monkeypatch.setattr(issuers, "calendar", calendar)
    store.set_fiscal_year_end(1, "0403")
    store.commit()
    many = [
        _claim(target_period_end=end, span=span)
        for span in ("quarter", "year")
        for end in ("2027-03-31", exact)
    ]

    def writer(prompt: str) -> str:
        quarter_ends = prompt.split("Coming fiscal quarter ends: ")[1].splitlines()[0]
        year_ends = prompt.split("Coming fiscal year ends: ")[1].splitlines()[0]
        assert exact in quarter_ends and exact in year_ends and "2027-03-31" not in prompt
        return json.dumps(many)

    done = commitments.extract(store, "ACME", "2026-09-30", writer, model="fake")
    assert (done["admitted"], done["rejected"]) == (2, {"duplicate": 2})
    claims = commitments.claims(store, "ACME", target="2027-03-31")
    assert {(c.target, c.span) for c in claims} == {(exact, "quarter"), (exact, "year")}
    assert {row["period_end"] for row in store.facts_by_id([c.fact_id for c in claims])} == {exact}


def test_compact_dkk_scale_is_admitted_from_the_quote(store: KernelStore) -> None:
    quote = "We expect revenue of around 50 bDKK."
    _passage(store, 2, quote)
    claim = _claim(passage_id=2, quote=quote, low=50e9, high=None, comparator="eq", unit="DKK")
    assert _extract(store, claim)["admitted"] == 1
    (held,) = commitments.claims(store, "ACME")
    assert (held.low, held.unit) == (50e9, "DKK")


@pytest.mark.parametrize(
    ("key", "measure"),
    [
        ("calc:yoy:fin:organic_revenue", "organic revenue growth"),
        ("segment:revenue[product=Semiconductors]", "semiconductor revenue"),
        ("kpi:ACME:lending_growth", "lending adjusted net revenue growth"),
    ],
)
def test_scoped_measures_belong_on_their_own_keys(
    store: KernelStore, key: str, measure: str
) -> None:
    quote = f"We expect {measure} of 12%."
    _passage(store, 2, quote)
    raw = _claim(passage_id=2, quote=quote, measure=measure, metric=key, comparator="eq",
                 low=12.0, high=None, unit="percent")  # fmt: skip
    texts = {p.passage_id: p for p in passages.document(store, 1)}
    claim, reason = commitments.admit(raw, texts, {key}, "2026-09-30")
    assert claim is not None and reason is None
    assert commitments.admit(raw | {"measure": "unfounded"}, texts, {key}, "2026-09-30") == (
        None,
        "measure_not_in_passage",
    )


def test_a_measure_may_be_named_by_words_apart_in_its_own_quote(store: KernelStore) -> None:
    growth = "representing year-over-year growth of 12%."
    _passage(store, 2, f"Revenue is expected to be higher, {growth}")
    _passage(store, 3, f"Cloud revenue is expected to be higher, {growth}")
    texts = {p.passage_id: p for p in passages.document(store, 1)}

    def said(passage_id: int, measure: str) -> tuple[bool, str | None]:
        raw = _claim(passage_id=passage_id, quote=texts[passage_id].text, measure=measure,
                     metric="calc:revenue_yoy", comparator="eq", low=12.0, high=None,
                     unit="percent")  # fmt: skip
        claim, reason = commitments.admit(
            raw, texts, {"calc:revenue_yoy"}, "2026-09-30", members={"cloud"}
        )
        return claim is not None, reason

    assert said(2, "revenue growth") == (True, None)
    assert said(2, "subscription revenue growth") == (False, "measure_not_in_passage")
    assert said(3, "revenue growth") == (False, "part_of_company")


def test_a_retyped_quote_is_matched_and_stored_in_the_source_s_own_characters(
    store: KernelStore,
) -> None:
    source = (
        "We\N{RIGHT SINGLE QUOTATION MARK}re guiding to\N{NO-BREAK SPACE}revenue of  $1.3"
        "\N{EN DASH}$1.4 billion \N{EM DASH} our \N{LEFT DOUBLE QUOTATION MARK}base"
        "\N{RIGHT DOUBLE QUOTATION MARK} case."
    )
    _passage(store, 2, f"Thank you. {source} Next.")
    typed = 'We\'re guiding to revenue of $1.3-$1.4 billion - our "base" case.'
    assert _extract(store, _claim(passage_id=2, quote=typed))["admitted"] == 1
    (claim,) = commitments.claims(store, "ACME")
    assert claim.quote == source
    changed = typed.replace("base", "bear")
    _passage(store, 3, "Another turn.")
    assert _extract(store, _claim(passage_id=2, quote=changed))["rejected"] == {
        "quote_not_in_passage": 1
    }


@pytest.mark.parametrize("broken", ["I cannot help with that.", '[{"passage_id": 1, "quo', ""])
def test_an_unreadable_answer_is_asked_again_and_never_read_as_no_guidance(
    store: KernelStore, broken: str
) -> None:
    with pytest.raises(commitments.UnreadableAnswerError):
        commitments.parse(broken)
    answers = [broken, json.dumps([_claim()])]

    def writer(_: str) -> str:
        return answers.pop(0)

    first = commitments.extract(store, "ACME", "2026-09-30", writer, model="fake")
    assert first["status"] == "parse_failed" and "admitted" not in first
    assert [r["status"] for r in store.runs("commitments")] == ["parse_failed"]
    again = commitments.extract(store, "ACME", "2026-09-30", writer, model="fake")
    assert (again["status"], again["admitted"]) == ("extracted", 1)
    reused = commitments.extract(store, "ACME", "2026-09-30", writer, model="fake")
    assert reused["status"] == "reused" and not answers


def test_a_true_empty_answer_is_reused_and_a_stuck_one_stops_after_three_tries(
    store: KernelStore,
) -> None:
    assert commitments.parse("None were given.\n```json\n[]\n```") == []
    assert commitments.parse('See [1]. [{"a": 1}] Done [2].') == [{"a": 1}]
    calls: list[str] = []

    def stuck(prompt: str) -> str:
        calls.append(prompt)
        return "no array"

    statuses = [
        commitments.extract(store, "ACME", "2026-09-30", stuck, model="fake")["status"]
        for _ in range(5)
    ]
    assert statuses == ["parse_failed"] * 3 + ["parse_failed_unchanged"] * 2 and len(calls) == 3
    _passage(store, 2, "New evidence starts again.")
    empty = [_extract(store)["status"] for _ in range(2)]
    assert empty == ["extracted", "reused"]


def test_unreadable_answers_do_not_make_a_guidance_stop(store: KernelStore) -> None:
    assert _extract(store, _claim())["admitted"] == 1
    store.insert_one(
        "runs",
        {"job": "commitments", "started_at": "2027-05-01", "status": "parse_failed",
         "detail_json": json.dumps({"ticker": "ACME", "period_end": "2027-03-31"})},
    )  # fmt: skip
    store.commit()
    got = sweep.guided(store, "ACME")
    assert got is not None and list(got[0]) == [got[1]]  # last looked in the quarter it guided


def test_what_the_company_wrote_is_read_before_its_call_and_cut_at_the_limit(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    prose = {"kind": "document_text", "speaker": None}
    _passage(store, 2, "Total 1 2 3 4 5 6 7 8 9", **prose)
    _passage(store, 3, "Row 10 20 30", kind="table", speaker=None)
    _passage(store, 4, "How is demand?", locator_json='{"speaker_role": "analyst"}')
    _passage(store, 5, "Acme expects a strong year.", **prose)
    _passage(store, 6, "Demand is strong.")
    prompts: list[str] = []

    def shown() -> list[str]:
        def writer(prompt: str) -> str:
            prompts.append(prompt)
            return "[]"

        commitments.extract(store, "ACME", "2026-09-30", writer, model="fake")
        body = prompts[-1].split("<passages>\n")[1].split("\n</passages>")[0]
        return [str(p["text"]) for p in json.loads(body)]

    assert [t.split()[0] for t in shown()] == ["Acme", "For", "Demand", "Total", "Row", "How"]
    monkeypatch.setattr(commitments, "MAX_PASSAGE_CHARS", len(GUIDE) + 33)
    assert shown() == ["Acme expects a strong year.", GUIDE, "Demand"]


WRITTEN = "For the fourth quarter Acme expects revenue of $1.35 billion."


def _release_and_call(store: KernelStore) -> None:
    """Passage 1 becomes the call's; passage 2 is the release's, filed before the call."""
    store.begin()
    store.insert_rows(
        "documents",
        [
            {"id": 7, "issuer_id": 1, "kind": "earnings_call_transcript", "sha256": "c" * 64,
             "source": "ir_doc", "period_end": "2026-09-30", "filed_at": "2026-11-09"}
        ],
    )  # fmt: skip
    store.conn.execute("UPDATE passages SET document_id = 7 WHERE id = 1")
    store.commit()
    _passage(store, 2, WRITTEN, kind="document_text", speaker=None)


def _written(**more: object) -> dict[str, object]:
    return _claim(passage_id=2, quote=WRITTEN, comparator="eq", low=1.35e9, high=None) | more


def test_written_guidance_stands_over_the_call_of_the_same_quarter(store: KernelStore) -> None:
    _release_and_call(store)
    _extract(store, _claim(), _written())
    (claim,) = commitments.claims(store, "ACME")
    assert (claim.low, claim.high, claim.document_id) == (1.35e9, None, 1)


def test_a_call_counts_where_nothing_is_written_and_when_it_is_newer(store: KernelStore) -> None:
    _release_and_call(store)
    _extract(store, _claim())
    (claim,) = commitments.claims(store, "ACME")
    assert (claim.low, claim.document_id) == (1.3e9, 7)
    later = _claim_fact(1, "fin:revenue", "2026-12-31", "2026-06-30", "eq", 1.1e9, "USD")
    store.begin()
    store.insert_rows("facts", [later | {"extractor": commitments.EXTRACTOR, "document_id": 1}])
    store.commit()
    (claim,) = commitments.claims(store, "ACME")  # an older written figure does not come back
    assert (claim.low, claim.made) == (1.3e9, "2026-09-30")


def test_a_deck_s_guidance_is_read_as_written(store: KernelStore) -> None:
    _release_and_call(store)
    deck = "Outlook\nFourth-quarter revenue of $1.36 billion"
    store.begin()
    store.insert_rows(
        "documents",
        [
            {"id": 8, "issuer_id": 1, "kind": "ir_presentation", "sha256": "d" * 64,
             "source": "aggregator:x", "period_end": "2026-09-30"}
        ],
    )  # fmt: skip
    store.insert_rows(
        "passages",
        [
            {"id": 30 + n, "document_id": 8, "kind": "deck_note", "text": text,
             "locator_json": json.dumps({"note": note, "prompt": "p"})}
            for n, (note, text) in enumerate([("guidance", deck), ("metric", "Users 5 million")])
        ],
    )  # fmt: skip
    store.commit()
    shown: list[str] = []

    def writer(prompt: str) -> str:
        shown.append(prompt)
        said = _written(passage_id=30, quote="Fourth-quarter revenue of $1.36 billion", low=1.36e9)
        return json.dumps([_claim(), said])

    commitments.extract(store, "ACME", "2026-09-30", writer, model="fake")
    assert "Users 5 million" not in shown[0]
    (claim,) = commitments.claims(store, "ACME")
    assert (claim.low, claim.document_id) == (1.36e9, 8)


def test_the_latest_kernel_claim_stands_before_older_and_carried_ones(store: KernelStore) -> None:
    def claim(fact_id: int, made: str, low: float, **more: object) -> dict[str, object]:
        row = _claim_fact(1, "fin:revenue", "2026-12-31", made, "ge", low, "USD", span="year")
        return row | {"id": fact_id} | more

    kernel = {"extractor": commitments.EXTRACTOR}
    store.begin()
    _claim_metrics(store, "fin:revenue")
    store.insert_rows(
        "facts",
        [
            claim(10, "2026-03-31", 5.0e9, **kernel),
            claim(11, "2026-06-30", 5.1e9, **kernel),
            # carried, with no recorded scale
            claim(12, "2026-09-30", 5.2, unit="actual", extractor=None),
        ],
    )
    store.commit()
    assert [c.fact_id for c in commitments.claims(store, "ACME")] == [11]
    assert [o.claim.fact_id for o in commitments.judge(store, "ACME", "2026-12-31")] == [11]
    assert [c.fact_id for c in commitments.claims(store, "ACME", every=True)] == [10, 11, 12]
    got = sweep.guided(store, "ACME")
    assert got is not None and len(got[0]) == 3  # reiterated guidance is still guidance


def test_recent_and_open_material_claims_lead_and_the_rest_fold() -> None:
    def claim(fact_id: int, metric: str, target: str) -> commitments.Claim:
        return commitments.Claim(
            fact_id, metric, "2025-01-01", target, "ge", 1.0, None, None, "", None
        )

    ends = ["2025-06-30", "2025-09-30", "2025-12-31", "2026-03-31", "2026-06-30", "2026-12-31"]
    said = [claim(n, "fin:revenue", end) for n, end in enumerate(ends)]
    minor = claim(9, "fin:accounts_payable", "2026-12-31")
    shown, folded = commitments.material_claims([*said, minor], {"fin:revenue"}, "2026-10-01")
    assert [c.fact_id for c in shown] == [1, 2, 3, 4, 5]
    assert [c.fact_id for c in folded] == [0, 9]


def test_the_company_page_folds_minor_claims_and_prompts_leave_them_out(
    store: KernelStore, tmp_path: Path
) -> None:
    long = "Filler words about the quarter. " * 40 + "We will ship 5 million widgets."
    carried: dict[str, object] = {"outcome": "beat", "realized": 6e6, "kpi_name": "Widgets"}
    store.begin()
    _claim_metrics(store, "fin:revenue", "fin:accounts_payable", "legacy:ACME:widgets")
    store.insert_rows(
        "facts",
        [
            _claim_fact(1, "fin:revenue", "2099-12-31", "2026-09-30", "ge", 9e9, "USD"),
            _claim_fact(1, "fin:accounts_payable", "2099-12-31", "2026-09-30", "ge", 1e9, "USD"),
            _claim_fact(1, "legacy:ACME:widgets", "2099-12-31", "2025-06-30", "ge", 5e6, "count",
                        legacy=carried) | {"excerpt": long},
        ],
    )  # fmt: skip
    store.commit()
    html = reader.company(store, "ACME", tmp_path)
    lead, _, fold = html.partition("Management commitments")[2].partition(
        "Older and minor commitments"
    )
    assert "<td>Revenue</td>" in lead and "<td>Revenue</td>" not in fold
    for minor in ("<td>Accounts payable</td>", "<td>Widgets</td>"):
        assert minor in fold and minor not in lead
    for key in ("fin:revenue", "fin:accounts_payable", "legacy:ACME:widgets"):
        assert key not in html  # the page names a metric in words, never by its stored key
    assert "We will ship 5 million widgets." in fold
    # no owner rule or core line is about widgets
    assert [c["metric"] for c in commitments.open_claims(store, "ACME", "2099-12-31")] == [
        "fin:revenue"
    ]
    assert len(commitments.due(store, "ACME", "2099-12-31")) == 1


def test_prompts_keep_a_carried_claim_only_when_its_kpi_is_material(ruled: KernelStore) -> None:
    named = {
        "total_revenue": "Total Revenue",  # a core line under its legacy name
        "active_users": "Active Users",  # an owner rule's KPI
        "seat_growth": "Seat growth",
        "free_cash_flow_margin": "Free cash flow margin",  # thesis_rules.json: calc:fcf_margin
        "non_gaap_operating_income": "Non-GAAP Operating Income",  # not the GAAP line
        # a ceiling the board sets, not the shares a quarter's cash-flow line repurchased
        "share_buyback_authorization": "Share buyback authorization",
    }
    ruled.begin()
    _claim_metrics(ruled, "kpi:ACME:trees_planted", *(f"legacy:ACME:{k}" for k in named))
    ruled.insert_rows(
        "facts",
        [
            _claim_fact(1, metric, "2026-12-31", "2026-09-30", "ge", 5.0, "actual",
                        legacy={"outcome": None, "kpi_name": name})
            for metric, name in [
                ("kpi:ACME:trees_planted", "Trees planted"),
                *((f"legacy:ACME:{key}", name) for key, name in named.items()),
            ]
        ],
    )  # fmt: skip
    ruled.commit()
    kept = {
        "legacy:ACME:total_revenue",
        "legacy:ACME:active_users",
        "legacy:ACME:seat_growth",
        "legacy:ACME:free_cash_flow_margin",
    }
    opened = commitments.open_claims(ruled, "ACME", "2026-12-31")
    assert {c["metric"] for c in opened} == kept
    assert {c["metric"] for c in commitments.due(ruled, "ACME", "2026-12-31")} == kept
    assert len(commitments.claims(ruled, "ACME")) == 7  # the company page still lists them all


@pytest.mark.parametrize(
    ("ticker", "lines", "rules", "kept", "dropped"),
    [
        (
            "VEEV",
            ["kpi:VEEV:rd_quality_subscription_revenue", "kpi:VEEV:non_gaap_operating_margin"],
            ["Subscription revenue YoY growth", "R&D Solutions revenue YoY growth",
             "Non-GAAP operating margin"],
            ["Total Revenue", "Subscription Revenue", "R&D Solutions revenue", "Revenue growth",
             # the core lines under their other common names
             "Capex", "EPS", "Diluted earnings per share", "Earnings per share", "Net sales",
             "Share repurchases", "Stock buybacks", "Common stock repurchased",
             "Operating profit", "Income from operations", "Free cash flow (USD)"],
            ["Non-GAAP Operating Income", "Non-GAAP Diluted EPS", "Normalized Billings",
             "Non-GAAP earnings per share", "Other income, net", "Stock-based compensation",
             "Commercial Solutions Subscription Revenue", "Non-GAAP Operating Cash Flow",
             "Subscription rev split; billings; NRR; customer count"],
        ),
        (
            "AVGO",
            ["kpi:AVGO:ai_semiconductor_revenue_yoy"],
            ["AI Semiconductor Revenue (Quarterly)", "Gross Margin (GAAP)"],
            ["AI Semiconductor Revenue", "AI Semiconductor revenue growth",
             "Gross margin decline, quarter-over-quarter"],
            ["AI networking revenue as percentage of total AI revenue", "ebitda_margin",
             "Networking as percentage of AI revenue", "Infrastructure Software Revenue (VMware)",
             "OpenAI infrastructure commitment", "Research and development", "Total backlog"],
        ),
        (
            "UBER",
            ["kpi:UBER:trips", "kpi:UBER:gross_bookings", "kpi:UBER:gross_bookings_growth_cc",
             "kpi:UBER:adjusted_ebitda"],
            ["Trips YoY growth", "Gross bookings YoY growth (constant-currency)",
             "Adjusted EBITDA margin (% of gross bookings)"],
            ["Adjusted EBITDA growth", "Adjusted EBITDA margin",
             "Constant currency gross bookings growth", "Gross bookings growth", "Gross bookings year-over-year growth", "Trips growth",
             "Trips year-over-year growth"],
            ["Non-GAAP EPS growth", "Free cash flow-to-repurchase commitment",
             "Auto insurance CPI year-over-year", "fully_driverless_av_fleet_on_uber",
             "Mobility trips growth", "q4_2026_non_gaap_eps_yoy_growth",
             "Share buyback authorization", "Uber credits on Expedia bookings",
             "Waymo Austin vehicles deployed"],
        ),
        (
            "RBRK",
            ["kpi:RBRK:subscription_nrr", "kpi:RBRK:subscription_arr"],
            ["Net revenue retention rate (NRR)", "Subscription ARR YoY growth",
             "SBC / subscription revenue"],
            ["Net revenue retention", "NRR", "Net revenue retention (NRR)", "Subscription ARR",
             "Total Revenue Growth"],
            ["Non-GAAP Gross Margin", "eps_adjusted_ex_sbc", "Gross retention"],
        ),
        (
            "DLO",
            ["kpi:DLO:nrr", "kpi:DLO:take_rate", "kpi:DLO:tpv"],
            ["TPV YoY growth (USD)", "Net revenue retention (NRR)",
             "Gross profit over TPV (take rate)"],
            ["Net revenue retention", "Net take rate", "Net take rate change",
             "Total Payment Volume growth (YoY)"],
            ["BNPL growth rate"],
        ),
        (
            "NU",
            ["kpi:NU:risk_adjusted_nim"],
            ["Risk-adjusted NIM YoY change (bps)"],
            ["Risk-adjusted Net Interest Margin"],
            ["Net interest margin", "Efficiency ratio", "cost-to-serve"],
        ),
        (
            "TMO",
            ["kpi:TMO:organic_revenue_growth"],
            ["Organic revenue growth"],
            ["Organic growth", "eps_diluted_yoy"],
            ["Normalized organic growth", "Adjusted Diluted EPS"],
        ),
        (
            "NOW",
            ["kpi:NOW:crpo_growth_cc"],
            ["cRPO growth (CC)"],
            ["Current remaining performance obligations", "Free cash flow margin"],
            ["Operating margin (non-GAAP)", "Remaining performance obligations",
             "Operating income margin headwind from Armis"],
        ),
    ],
)  # fmt: skip
def test_carried_claims_match_the_owners_metrics_under_the_names_calls_use(
    store: KernelStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ticker: str,
    lines: list[str],
    rules: list[str],
    kept: list[str],
    dropped: list[str],
) -> None:
    """Carried KPI names on the live database (2026-12-24) and other common spellings, against
    the owner's rule names."""
    rule = {"comparator": "lt", "consecutive_periods": 1, "threshold": 1, "unit": "percent"}
    entries = [rule | {"rule_id": name, "kpi_name": name} for name in rules]
    (tmp_path / f"{ticker}.json").write_text(json.dumps({"break_rules": entries}))
    monkeypatch.setattr(thesis, "DEFAULT_ROOT", tmp_path)
    reported = [*commitments.MATERIAL, *lines]
    named = {f"legacy:{ticker}:{n}": name for n, name in enumerate([*kept, *dropped])}
    store.begin()
    store.insert_rows("issuers", [{"id": 2, "ticker": ticker, "list_type": "portfolio"}])
    store.ensure_metrics([{"key": k, "family": "kpi", "label": k} for k in reported])
    _claim_metrics(store, *named)
    store.insert_rows(
        "facts", [_fact(k, "2026-09-30", "Q3", 1.0) | {"issuer_id": 2} for k in reported]
    )
    store.insert_rows(
        "facts",
        [
            _claim_fact(2, metric, "2026-12-31", "2026-09-30", "ge", 5.0, "actual",
                        legacy={"outcome": None, "kpi_name": name})
            for metric, name in named.items()
        ],
    )  # fmt: skip
    store.commit()
    opened = commitments.open_claims(store, ticker, "2026-12-31")
    assert {named[c["metric"]] for c in opened} == set(kept)


def test_a_carried_claim_named_by_a_metrics_label_is_material(ruled: KernelStore) -> None:
    ruled.begin()
    ruled.conn.execute("UPDATE metrics SET label = 'Logins' WHERE key = 'kpi:ACME:active_users'")
    ruled.conn.execute("UPDATE metrics SET label = 'Active users' WHERE key = 'kpi:ACME:seats'")
    _claim_metrics(ruled, "legacy:ACME:payers")
    ruled.insert_rows(
        "facts",
        [
            _claim_fact(1, "legacy:ACME:payers", "2026-12-31", "2026-09-30", "ge", 5.0, "count",
                        legacy={"outcome": None, "kpi_name": "ACTIVE USERS"})
        ],
    )  # fmt: skip
    ruled.commit()
    assert len(commitments.open_claims(ruled, "ACME", "2026-12-31")) == 1


def _ran(store: KernelStore, status: str, started: str, **detail: object) -> None:
    head = {"ticker": "ACME", "period_end": "2026-09-30"}
    store.insert_one(
        "runs",
        {"job": "commitments", "started_at": started, "status": status,
         "detail_json": json.dumps(head | detail)},
    )  # fmt: skip
    store.commit()


def test_a_newer_read_keeps_what_it_left_out_and_still_holds(store: KernelStore) -> None:
    """Append-only: only a new figure for the same item, or the owner, takes a claim away."""
    year = _claim(target_period_end="2027-12-31", span="year")
    assert _extract(store, _claim(), year)["admitted"] == 2
    said = "For the fourth quarter we now expect revenue of $1.5 billion."
    _passage(store, 2, said)
    new = _claim(passage_id=2, quote=said, comparator="eq", low=1.5e9, high=None)
    again = _extract(store, new)
    assert (again["returned"], again["admitted"], again["kept"]) == (1, 2, 1)
    assert [(c.target, c.low) for c in commitments.claims(store, "ACME")] == [
        ("2026-12-31", 1.5e9),
        ("2027-12-31", 1.3e9),
    ]
    (_, kept) = commitments.claims(store, "ACME")
    facts.override(store, kept.fact_id, "reject", "not guidance")
    _passage(store, 3, "More evidence, so the quarter is read again.")
    assert _extract(store, new)["kept"] == 0


def test_a_newer_read_that_finds_no_claims_replaces_unproven_ones(store: KernelStore) -> None:
    assert _extract(store, _claim())["admitted"] == 1
    store.conn.execute(  # as prompt versions before 5 kept a claim: with no measure to check
        "UPDATE passages SET text = ? WHERE id = 1", (GUIDE.replace("revenue", "sales"),)
    )
    later = "2099-01-01T00:00:00+00:00"
    _ran(store, "parse_failed", later, answer="no array")
    _ran(store, "ok", later, returned=0, admitted=0)  # may be an old unreadable answer
    _ran(store, "ok", later, period_end="2026-06-30", returned=0, admitted=0, answer="[]")
    _ran(store, "ok", later, ticker="OTHER", returned=0, admitted=0, answer="[]")
    assert len(commitments.claims(store, "ACME")) == 1  # none of these read the quarter
    _passage(store, 2, "New evidence, so the quarter is read again.")
    empty = _extract(store)
    assert (empty["status"], empty["admitted"], empty["answer"]) == ("extracted", 0, "[]")
    assert commitments.claims(store, "ACME") == []
    assert commitments.claims(store, "ACME", every=True) == []
    assert commitments.open_claims(store, "ACME", "2026-12-31") == []


def test_a_newer_read_replaces_older_claims_about_another_target_too(store: KernelStore) -> None:
    old = {
        "extractor": commitments.EXTRACTOR,
        "extractor_version": "kernel-commitments@4",
        "captured_at": "2026-10-01T00:00:00+00:00",
    }
    store.begin()
    _claim_metrics(store, "fin:revenue")
    store.insert_rows(
        "facts",
        [_claim_fact(1, "fin:revenue", "2026-12-31", "2026-09-30", "ge", 1.3e9, "USD") | old],
    )
    store.commit()
    assert len(commitments.open_claims(store, "ACME", "2026-12-31")) == 1
    said = "For the first quarter we expect revenue of $1.5 billion."
    _passage(store, 2, said)
    first = _claim(passage_id=2, quote=said, comparator="eq", low=1.5e9, high=None,
                   target_period_end="2027-03-31")  # fmt: skip
    assert _extract(store, first)["admitted"] == 1
    (claim,) = commitments.claims(store, "ACME", every=True)
    assert claim.target == "2027-03-31"
    assert store.facts_by_id([claim.fact_id])[0]["extractor_version"] == "kernel-commitments@5"
    assert commitments.open_claims(store, "ACME", "2026-12-31") == []
    assert commitments.judge(store, "ACME", "2026-12-31") == []
    assert len(commitments.open_claims(store, "ACME", "2027-03-31")) == 1


def test_an_old_empty_ok_run_without_its_answer_is_asked_once_more(store: KernelStore) -> None:
    assert _extract(store)["status"] == "extracted"
    store.conn.execute("UPDATE runs SET detail_json = json_remove(detail_json, '$.answer')")
    store.commit()
    assert [_extract(store)["status"] for _ in range(2)] == ["extracted", "reused"]


def test_claims_found_after_an_empty_read_stand(store: KernelStore) -> None:
    _ran(store, "ok", "2026-01-01T00:00:00+00:00", returned=0, admitted=0, answer="[]")
    assert _extract(store, _claim())["admitted"] == 1
    assert len(commitments.claims(store, "ACME")) == 1


def _said(
    quote: str, low: float, high: float | None = None, basis: str | None = None
) -> commitments.Claim:
    return commitments.Claim(
        1, "calc:operating_margin", "2026-09-30", "2026-12-31", "range" if high else "eq", low,
        high, "percent", quote, None, basis=basis,
    )  # fmt: skip


@pytest.mark.parametrize(
    ("quote", "basis"),
    [
        ("We expect non-GAAP operating margin of 31%.", ADJUSTED),
        ("We expect non\N{NON-BREAKING HYPHEN}GAAP operating margin of 31%.", ADJUSTED),
        ("We expect adjusted operating margin of 31%, up from 29%.", ADJUSTED),
        ("On a pro forma basis, we expect operating margin of 31%.", ADJUSTED),
        ("We expect GAAP operating margin of 31%.", GAAP),
        ("We expect operating margin of 31% on a GAAP basis.", GAAP),
        # No basis named, both named, or a lone "GAAP" that may be another figure's.
        ("We expect operating margin of 31% as our core business grows.", None),
        ("We expect GAAP operating margin of 14% and non-GAAP operating margin of 31%.", None),
        ("We expect operating margin of 31%, and GAAP diluted shares of 1.04 billion.", None),
    ],
)
def test_without_a_stored_basis_the_only_one_a_quote_names_stands(
    quote: str, basis: str | None
) -> None:
    assert commitments.claim_basis(_said(quote, 31.0)) == basis


def test_both_ends_of_a_gaap_range_are_the_claims_own_figures() -> None:
    quote = "We expect GAAP operating margin of 30% to 32%."
    assert commitments.claim_basis(_said(quote, 30.0, 32.0)) == GAAP


@pytest.mark.parametrize(
    ("stored", "basis"),
    [("gaap", GAAP), ("GAAP", GAAP), ("non_gaap", ADJUSTED), ("non-gaap", ADJUSTED),
     ("adjusted", ADJUSTED), ("unknown", None), (None, None)],
)  # fmt: skip
def test_a_stored_basis_stands_over_the_quote(stored: str | None, basis: str | None) -> None:
    assert commitments.claim_basis(_said("Operating margin of 31%", 31.0, basis=stored)) == basis
    other = "non-GAAP" if basis == GAAP else "GAAP"
    read = commitments.claim_basis(_said(f"{other} operating margin of 31%", 31.0, basis=stored))
    assert read == (basis or GAAP)
    both = "GAAP operating margin of 14% and non-GAAP operating margin of 31%"
    assert commitments.claim_basis(_said(both, 31.0, basis=stored)) == basis


MARGIN = "we expect operating margin of 31%"


@pytest.mark.parametrize(
    ("said", "text", "basis"),
    [
        ("non_gaap", f"For 2027, {MARGIN} (non-GAAP).", ADJUSTED),
        ("Non-GAAP", f"On a non-GAAP basis, {MARGIN}.", ADJUSTED),  # outside the quote
        ("gaap", f"On a GAAP basis, {MARGIN}.", GAAP),
        ("GAAP", f"On a GAAP basis, {MARGIN}.", GAAP),
        ("non_gaap", f"All our guidance is non-GAAP. For 2027, {MARGIN}.", ADJUSTED),
        # Words that are not there, that say the other basis, or that are another figure's.
        ("gaap", f"For 2027, {MARGIN}.", None),
        ("non_gaap", f"For 2027, {MARGIN}.", None),
        ("non_gaap", f"Excluding stock-based compensation, {MARGIN}.", None),  # names no basis
        ("gaap", f"On a non-GAAP basis, {MARGIN}.", None),
        ("non_gaap", f"On a GAAP basis, {MARGIN}.", None),
        ("gaap", f"All our guidance is non-GAAP. For 2027, {MARGIN}.", None),
        ("non_gaap", f"Non-GAAP gross margin was 60%. For 2027, {MARGIN}.", None),
        ("non_gaap", f"We do not provide GAAP guidance. For 2027, {MARGIN}.", None),
        # Two bases near the figure: the model says which one is the figure's.
        ("non_gaap", f"GAAP margin will be 14%, and {MARGIN} (non-GAAP).", ADJUSTED),
        (
            "non_gaap",
            f"All guidance is non-GAAP. We reconcile it to GAAP. For 2027, {MARGIN}.",
            ADJUSTED,
        ),
        # Not a basis.
        ("adjusted", f"On an adjusted basis, {MARGIN}.", None),
        ("ifrs", f"On a GAAP basis, {MARGIN}.", None),
        (["gaap"], f"On a GAAP basis, {MARGIN}.", None),
        (None, f"On a GAAP basis, {MARGIN}.", None),
    ],
)
def test_an_extracted_basis_is_stored_only_when_the_passage_bears_it_out(
    store: KernelStore, said: object, text: str, basis: str | None
) -> None:
    _passage(store, 2, text)
    claim = _claim(passage_id=2, quote=MARGIN, measure="operating margin",
                   metric="calc:operating_margin", comparator="eq", low=31.0, high=None,
                   unit="percent", basis=said)  # fmt: skip
    assert _extract(store, claim)["admitted"] == 1  # an unsupported basis never costs the claim
    (held,) = commitments.claims(store, "ACME")
    (row,) = store.facts_by_id([held.fact_id])
    assert (row["basis"], held.basis) == (basis, basis)
    if basis is not None:
        assert commitments.claim_basis(held) == basis


@pytest.mark.parametrize("said", [GAAP, ADJUSTED])
def test_the_quotes_own_basis_decides_before_the_words_around_it(
    store: KernelStore, said: str
) -> None:
    quote = "we expect adjusted operating margin of 31%"
    _passage(store, 2, f"GAAP results follow. On a GAAP basis we lose money, but {quote}.")
    claim = _claim(passage_id=2, quote=quote, measure="adjusted operating margin",
                   metric="calc:operating_margin", comparator="eq", low=31.0, high=None,
                   unit="percent", basis=said)  # fmt: skip
    assert _extract(store, claim)["admitted"] == 1
    (held,) = commitments.claims(store, "ACME")
    assert held.basis == (ADJUSTED if said == ADJUSTED else None)
    assert commitments.claim_basis(held) == ADJUSTED


def test_a_claim_with_no_basis_in_the_answer_is_admitted_without_one(store: KernelStore) -> None:
    assert _extract(store, _claim())["admitted"] == 1
    (held,) = commitments.claims(store, "ACME")
    assert held.basis is None


HEADS = "Net sales Operating profit million yen million yen yen yen"
ROW = "2,050,000 (11.4) 370,000 2.7 Year ending March 31, 2027 (forecast) 268.90"


@pytest.mark.parametrize(
    ("source", "quote", "value", "stated"),
    [
        # The word on a number is its scale, and nothing else is.
        ("", "$7.5 billion", 7.5e9, True),
        ("A million reasons.", "$7.5 billion", 7.5e6, False),
        ("", "EPS of 25 cents to 35 cents", 0.25, True),
        ("", "EPS of 25 cents to 35 cents", 25.0, False),
        ("", "a margin of 12% and 10 cents of EPS", 0.12, False),
        ("", "up 50 basis points", 0.5, True),
        # A number without one takes a scale its quote names.
        ("", "between $7.0 and $7.5 billion", 7.0e9, True),
        ("", "EUR 110 to EUR 130 million", 1.1e8, True),
        ("", "roughly 10 to 11 cents of EPS", 0.10, True),
        ("In thousands.", "between $7.0 and $7.5 billion", 7.0e3, False),
        ("", "between $900 million and $1.2 billion", 9.0e11, False),
        # Else one its source names, such as a table's heading.
        (HEADS, ROW, 2.05e12, True),
        (HEADS, ROW, 3.7e11, True),
        (HEADS, ROW, 3.7e14, False),
        ("", ROW, 3.7e11, False),
        ("60 cents a year ago.", "growth of 20", 0.2, False),
        # A rounded figure is not the figure.
        ("", "$7.0 billion", 7.04e9, False),
        ("", "Around 50 bDKK", 50.0, False),
        ("", "9 bnEUR", 9e9, True),
        ("", "75mGBP", 75e6, True),
        ("", "100 mnUSD", 100e6, True),
        ("", "Between 40 and 50 bDKK", 40e9, True),
        ("", "50 bWidgets", 50e9, False),
    ],
)
def test_a_quote_states_a_value_at_the_scale_printed_for_it(
    source: str, quote: str, value: float, stated: bool
) -> None:
    assert artifacts.states(value, quote, source) is stated


def test_a_refused_claim_is_kept_whole_with_its_reason(store: KernelStore) -> None:
    wrong = _claim(low=1.5e9)
    assert _extract(store, wrong)["refused"] == [{"reason": "number_not_in_quote", "claim": wrong}]


@pytest.mark.parametrize(
    ("quote", "measure", "metric", "low", "unit", "reason"),
    [
        ("Our guide is now 80 basis points of margin expansion.", "margin",
         "calc:operating_margin", 0.8, "percent", "change_not_level"),
        ("We expect margin to expand by 80 to 100 bps.", "margin",
         "calc:operating_margin", 0.8, "percent", "change_not_level"),
        ("We expect revenue of around 50 bDKK.", "revenue",
         "fin:revenue", 50e9, "USD", "currency_not_in_quote"),
        ("We expect revenue of around 50 bDKK.", "revenue", "fin:revenue", 50e9, "DKK", None),
        ("We expect revenue excluding acquisitions of $2 billion.", "revenue excluding acquisitions",
         "fin:revenue", 2e9, "USD", None),
    ],
)  # fmt: skip
def test_a_claim_is_a_level_in_the_currency_its_quote_prints(
    quote: str, measure: str, metric: str, low: float, unit: str, reason: str | None
) -> None:
    passage = passages.Passage(1, 1, "transcript_turn", "Jane Roe", None, None, None, quote)
    raw = {
        "passage_id": 1, "quote": quote, "measure": measure, "metric": metric, "low": low,
        "comparator": "eq", "unit": unit, "span": "year", "target_period_end": "2027-12-31",
    }  # fmt: skip
    claim, why = commitments.admit(raw, {1: passage}, {metric}, "2026-12-31")
    assert why == reason and (claim is None) == (reason is not None)


def test_a_measure_from_another_sentence_sets_no_basis() -> None:
    text = "We expect GAAP diluted EPS of $2.1. Adjusted EPS of $7.2 is our target."
    passage = passages.Passage(1, 1, "transcript_turn", "Jane Roe", None, None, None, text)
    raw = {
        "passage_id": 1, "quote": "Adjusted EPS of $7.2 is our target.", "basis": "gaap",
        "measure": "GAAP diluted EPS", "metric": "fin:eps_diluted", "low": 7.2, "unit": "USD",
        "comparator": "eq", "span": "year", "target_period_end": "2027-12-31",
    }  # fmt: skip
    claim, _ = commitments.admit(raw, {1: passage}, {"fin:eps_diluted"}, "2026-12-31")
    assert claim is not None and claim["basis"] is None


def test_segment_guidance_admitted_and_dual_written_to_guidance_table(store: KernelStore) -> None:
    text = (
        "For Q1 2027, we expect Cloud revenue of $31 billion to $32 billion in constant currency, "
        "and total revenue of $160 billion to $165 billion."
    )
    store.begin()
    doc_id = store.insert_one(
        "documents",
        {
            "issuer_id": 1,
            "kind": "earnings_release",
            "source": "ir",
            "period_end": "2026-12-31",
            "url": "https://example.test/q4",
            "sha256": "abc123",
        },
    )
    pid = store.insert_one(
        "passages",
        {
            "document_id": doc_id,
            "kind": "release_page",
            "text": text,
            "speaker": "CFO",
            "locator_json": "{}",
        },
    )
    store.commit()
    p = passages.Passage(pid, doc_id, "release_page", "CFO", None, None, None, text)

    # Without explicit segment, part-of-company claim is still rejected.
    raw_no_seg = {
        "passage_id": pid,
        "quote": "Cloud revenue of $31 billion to $32 billion in constant currency",
        "measure": "Cloud revenue",
        "metric": "fin:revenue",
        "comparator": "range",
        "low": 31e9,
        "high": 32e9,
        "unit": "USD",
        "span": "quarter",
        "target_period_end": "2027-03-31",
    }
    c_none, why = commitments.admit(
        raw_no_seg, {pid: p}, {"fin:revenue"}, "2026-12-31", members={"cloud"}
    )
    assert c_none is None and why == "part_of_company"

    # Ungrounded segment is rejected.
    c_bad, why_bad = commitments.admit(
        raw_no_seg | {"segment": "Mars"},
        {pid: p},
        {"fin:revenue"},
        "2026-12-31",
        members={"cloud"},
    )
    assert c_bad is None and why_bad == "segment_not_in_passage"

    # Explicit grounded segment is admitted with fx_basis='constant_currency'.
    c_seg, why_seg = commitments.admit(
        raw_no_seg | {"segment": "Cloud"},
        {pid: p},
        {"fin:revenue"},
        "2026-12-31",
        members={"cloud"},
    )
    assert why_seg is None and c_seg is not None
    assert c_seg["segment"] == "Cloud" and c_seg["fx_basis"] == "constant_currency"

    # Company-wide guidance alongside segment guidance: both survive _distinct and dual-write.
    raw_total = {
        "passage_id": pid,
        "quote": "total revenue of $160 billion to $165 billion",
        "measure": "total revenue",
        "metric": "fin:revenue",
        "comparator": "range",
        "low": 160e9,
        "high": 165e9,
        "unit": "USD",
        "span": "quarter",
        "target_period_end": "2027-03-31",
    }
    admitted, detail = commitments.read(
        "ACME",
        "2026-12-31",
        [p],
        {"fin:revenue": None},
        lambda _prompt: json.dumps([raw_no_seg | {"segment": "Cloud"}, raw_total]),
        members={"cloud"},
    )
    assert len(admitted) == 2

    commitments.store(
        store,
        1,
        "2026-12-31",
        admitted,
        detail,
        texts=[p],
        keys={"fin:revenue": None},
        members={"cloud"},
    )
    standing = commitments.standing_guidance(store, "ACME", as_of="2027-01-15")
    assert len(standing) == 2
    by_seg = {g["segment_dim"]: g for g in standing}
    assert set(by_seg) == {"", "Cloud"}
    assert by_seg["Cloud"]["fx_basis"] == "constant_currency"
    assert by_seg["Cloud"]["low"] == 31e9 and by_seg["Cloud"]["high"] == 32e9
    assert by_seg[""]["low"] == 160e9 and by_seg[""]["fx_basis"] == "reported"
    assert len(commitments.standing_guidance(store, "ACME", include_segments=False)) == 1
