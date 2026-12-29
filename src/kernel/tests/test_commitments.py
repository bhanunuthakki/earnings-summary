"""Management commitments: admitted only when the source supports them; judged in code."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from kernel import commitments, loop, prebrief, reader, sweep, thesis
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
        passage_id=2, quote=said, metric="calc:yoy:kpi:ACME:seats", comparator="ge", low=12.0,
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


def test_one_claim_per_metric_target_and_span_and_a_cap(store: KernelStore) -> None:
    assert commitments.MAX_CLAIMS <= 10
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
    many = [_claim(target_period_end=f"20{n}-12-31") for n in range(30, 43)]
    _passage(store, 5, "A new passage, so the quarter is read again.")
    capped = _extract(store, *many)
    assert capped["admitted"] == commitments.MAX_CLAIMS
    assert capped["rejected"] == {"over_cap": 13 - commitments.MAX_CLAIMS}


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


def test_passages_are_read_management_first_and_cut_at_the_limit(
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

    assert [t.split()[0] for t in shown()] == ["For", "Demand", "Acme", "Total", "Row", "How"]
    monkeypatch.setattr(commitments, "MAX_PASSAGE_CHARS", len(GUIDE) + 6)
    assert shown() == [GUIDE, "Demand"]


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


def test_a_newer_read_that_finds_no_claims_replaces_the_older_ones(store: KernelStore) -> None:
    assert _extract(store, _claim())["admitted"] == 1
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
    old = {"extractor": commitments.EXTRACTOR, "captured_at": "2026-10-01T00:00:00+00:00"}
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
    assert [c.target for c in commitments.claims(store, "ACME")] == ["2027-03-31"]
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


GAAP, ADJUSTED = "gaap", "non_gaap"


def _said(
    quote: str, low: float, high: float | None = None, basis: str | None = None
) -> commitments.Claim:
    return commitments.Claim(
        1, "calc:operating_margin", "2026-09-30", "2026-12-31", "range" if high else "eq", low,
        high, "percent", quote, None, basis=basis,
    )  # fmt: skip


@pytest.mark.parametrize(
    ("quote", "bases"),
    [
        # A figure whose digits end another one, or that another one rounds to.
        ("non-GAAP {om} of 12% and GAAP {om} of 2%", {2.0: GAAP, 12.0: ADJUSTED}),
        ("GAAP {om} of 2% and non-GAAP {om} of 12%", {2.0: GAAP, 12.0: ADJUSTED}),
        ("GAAP {om} of 14% and non-GAAP {om} of 4%", {14.0: GAAP, 4.0: ADJUSTED}),
        ("GAAP {om} of 14% and non-GAAP {om} of 14.5%", {14.0: GAAP, 14.5: ADJUSTED}),
        # Words between the basis and the measure.
        ("GAAP full-year {om} of 14% and non-GAAP full-year {om} of 31%",
         {14.0: GAAP, 31.0: ADJUSTED}),
        ("GAAP fourth-quarter EPS of $1.20 and adjusted Q4 2026 EPS of $3.90",
         {1.2: GAAP, 3.9: ADJUSTED}),
        ("GAAP Q4 {om} of 14% and non-GAAP FY26 {om} of 31%", {14.0: GAAP, 31.0: ADJUSTED}),
        # A loss, which a claim can hold as a negative figure.
        ("GAAP net loss per share of $0.50 and non-GAAP net loss per share of $0.10",
         {-0.5: GAAP, 0.5: GAAP, -0.1: ADJUSTED, 0.1: ADJUSTED}),
        # One name for two figures.
        ("GAAP and non-GAAP {om} of 14% and 31%, respectively", {14.0: GAAP, 31.0: ADJUSTED}),
        ("non-GAAP and GAAP {om} of 31% and 14%, respectively", {14.0: GAAP, 31.0: ADJUSTED}),
        ("GAAP and non-GAAP {om} of 14%-15% and 31%-32%",
         {14.0: GAAP, 15.0: GAAP, 31.0: ADJUSTED, 32.0: ADJUSTED}),
        ("GAAP {om} and non-GAAP {om} of 14% and 31%", {14.0: GAAP, 31.0: ADJUSTED}),
        # Two names for two figures.
        ("GAAP net loss per share and non-GAAP earnings per share of $0.50 and $0.10, respectively",
         {0.5: GAAP, 0.1: ADJUSTED}),
        ("GAAP operating income and non-GAAP {om} of $50 million and 31%",
         {50e6: GAAP, 31.0: ADJUSTED}),
        ("GAAP operating income and non-GAAP {om} of $50 million to $55 million and 31% to 32% "
         "for the full year", {50e6: GAAP, 55e6: GAAP, 31.0: ADJUSTED, 32.0: ADJUSTED}),
        ("GAAP revenue and adjusted EBITDA of $90 million and $20 million, respectively",
         {90e6: GAAP, 20e6: ADJUSTED}),
        ("GAAP {om} of 14% and non-GAAP of 31%", {14.0: GAAP, 31.0: ADJUSTED}),
        ("GAAP {om} of 14%, and non-GAAP of 31%, up from 29%", {14.0: GAAP, 29.0: ADJUSTED}),
        ("a gap from GAAP {om} to non-GAAP {om} of 31%", {31.0: ADJUSTED}),
        ("GAAP and non-GAAP {om} of 14%", {14.0: None}),
        ("GAAP or non-GAAP {om} of 14%", {14.0: None}),
        ("{om} on both a GAAP and a non-GAAP basis of 14%", {14.0: None}),
        # Two bases that are not one label: the last one is the figure's.
        ("GAAP net income and non-GAAP {om} of 31% and $4 billion of cash", {31.0: ADJUSTED}),
        ("GAAP net income and non-GAAP {om} of 31% and 35% growth", {31.0: ADJUSTED}),
        ("to go from GAAP {om} to non-GAAP {om} of 31%", {31.0: ADJUSTED}),
        ("positive GAAP {om} and adjusted tax rate of 20%", {20.0: ADJUSTED}),
        ("GAAP and non-GAAP growth, with non-GAAP {om} of 31%", {31.0: ADJUSTED}),
        # The second figure is the first one's comparison, not the other measure's.
        ("positive GAAP net income and non-GAAP {om} of 31% versus 29% in the prior year",
         {31.0: ADJUSTED}),
        ("positive GAAP net income and non-GAAP {om} of 31%, or 33% excluding FX",
         {31.0: ADJUSTED}),
        ("positive GAAP operating income and non-GAAP operating income of $50 million versus "
         "$40 million last year", {50e6: ADJUSTED}),
        ("GAAP and non-GAAP margin of 14% versus 31%", {14.0: GAAP, 31.0: ADJUSTED}),
        # A basis that is no figure's.
        ("to be GAAP profitable and deliver non-GAAP {om} of 31% and 35% growth",
         {31.0: ADJUSTED}),
        ("to be GAAP profitable with {om} of 31%", {31.0: None}),
        ("GAAP profitability and {om} of 31%", {31.0: None}),
        ("GAAP profitability of 14%", {14.0: GAAP}),
        ("to remain profitable on a GAAP basis with {om} of 31%", {31.0: None}),
        ("to be profitable for the full year on a GAAP basis, with {om} of 31%", {31.0: None}),
        ("profitability on both a GAAP and a non-GAAP basis and {om} of 31%", {31.0: None}),
        ("profitability on a GAAP basis and non-GAAP {om} of 31%", {31.0: ADJUSTED}),
        ("profitability on a GAAP basis of 14%", {14.0: GAAP}),
        ("net income, GAAP and non-GAAP, of $14 and $31", {14.0: GAAP, 31.0: ADJUSTED}),
        # The basis after the figure.
        ("{om} of 14% on a GAAP basis and 31% on a non-GAAP basis", {14.0: GAAP, 31.0: ADJUSTED}),
        ("{om} of 31% (non-GAAP) and 14% (GAAP)", {14.0: GAAP, 31.0: ADJUSTED}),
        ("GAAP {om} of 14% versus 31% (non-GAAP)", {14.0: GAAP, 31.0: ADJUSTED}),
        ("{om} of 31% for the full year on a non-GAAP basis", {31.0: ADJUSTED}),
        ("{om} of 14% on a GAAP basis, or 31% excluding stock compensation on a non-GAAP basis",
         {14.0: GAAP, 31.0: ADJUSTED}),
        ("{om} of 31%, on an adjusted basis", {31.0: ADJUSTED}),
        ("{om} between 30% and 31% (non-GAAP)", {30.0: ADJUSTED, 31.0: ADJUSTED}),
        ("14% GAAP {om} and 31% non-GAAP {om}", {14.0: GAAP, 31.0: ADJUSTED}),
        ("non-GAAP {om} 31% GAAP {om} 14%", {14.0: GAAP, 31.0: ADJUSTED}),
        # The basis of another measure, or of another figure, is not this one's.
        ("GAAP gross margin of 60% and non-GAAP of 65%, and {om} of 20%", {20.0: None}),
        ("GAAP gross margins of 60% and operating margins of 20%", {60.0: GAAP, 20.0: None}),
        ("GAAP revenue of $10 billion and a 31% {om}", {31.0: None}),
        ("{om} of 31%, versus GAAP {om} of 14%", {14.0: GAAP, 31.0: None}),
        ("{om} of 31.5% and free cash flow margin of 35%, and GAAP diluted weighted average "
         "outstanding shares of 1.04 billion", {31.5: None, 35.0: None}),
        # Not words of a basis.
        ("{om} of 18% as our core business grows", {18.0: None}),
        ("core {om} of 18% on underlying demand", {18.0: None}),
        # Other dashes a source prints.
        ("non\N{NON-BREAKING HYPHEN}GAAP {om} of 31%", {31.0: ADJUSTED}),
        ("GAAP and non-GAAP {om} of 14%\N{EN DASH}15% and 31%\N{EN DASH}32%",
         {14.0: GAAP, 31.0: ADJUSTED}),
    ],
)  # fmt: skip
def test_each_figure_of_a_quote_keeps_its_own_basis(
    quote: str, bases: dict[float, str | None]
) -> None:
    text = f"We expect {quote.format(om='operating margin')}."
    assert {low: commitments.claim_basis(_said(text, low)) for low in bases} == bases


@pytest.mark.parametrize(
    ("quote", "basis"),
    [
        ("We expect to be GAAP profitable and deliver non-GAAP operating margin of 31%.", ADJUSTED),
        ("While we don't guide to GAAP, we expect non-GAAP operating margin of 31%.", ADJUSTED),
        ("While we don\N{RIGHT SINGLE QUOTATION MARK}t guide to GAAP, we expect operating margin "
         "of 31%.", None),
        ("We do not provide GAAP guidance, but we expect operating margin of 31%.", None),
        ("While we don't guide on a GAAP basis, we expect operating margin of 31%.", None),
        (
            "We do not provide guidance on a GAAP basis, but we expect operating margin of 31%.",
            None,
        ),
        ("We do not expect margin on a GAAP basis to exceed 31%.", GAAP),
        ("We do not expect GAAP operating margin above 31%.", GAAP),
        ("We don't guide to GAAP, and non-GAAP operating margin should be 31%.", ADJUSTED),
        ("We don't guide to GAAP or non-GAAP, but we expect operating margin of 31%.", None),
        ("All our guidance is non-GAAP. We expect operating margin of 31%.", ADJUSTED),
    ],
)  # fmt: skip
def test_a_basis_named_for_something_else_is_not_the_figures(quote: str, basis: str | None) -> None:
    assert commitments.claim_basis(_said(quote, 31.0)) == basis


def test_a_negated_label_of_two_bases_still_gives_each_figure_its_own() -> None:
    quote = "We do not expect GAAP and non-GAAP operating margin to fall below 14% and 31%."
    assert commitments.claim_basis(_said(quote, 14.0)) == GAAP
    assert commitments.claim_basis(_said(quote, 31.0)) == ADJUSTED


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


def test_the_top_of_a_range_gives_the_basis_its_bottom_does_not() -> None:
    quote = "Operating margin of 30% at the low end and 32% (non-GAAP) at the high end."
    assert commitments.claim_basis(_said(quote, 30.0)) is None
    assert commitments.claim_basis(_said(quote, 30.0, 32.0)) == ADJUSTED


def test_the_prompt_asks_for_the_basis_of_each_figure() -> None:
    asked = commitments.prompt("ACME", "2026-09-30", ["fin:revenue"], [])
    assert '"basis": "gaap" or "non_gaap"' in asked and "else null}" in asked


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
        ("gaap", f"We do not provide GAAP guidance. For 2027, {MARGIN}.", None),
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
    claim = _claim(passage_id=2, quote=MARGIN, metric="calc:operating_margin", comparator="eq",
                   low=31.0, high=None, unit="percent", basis=said)  # fmt: skip
    assert _extract(store, claim)["admitted"] == 1  # an unsupported basis never costs the claim
    (held,) = commitments.claims(store, "ACME")
    (row,) = store.facts_by_id([held.fact_id])
    assert (row["basis"], held.basis) == (basis, basis)
    if basis is not None:
        assert commitments.claim_basis(held) == basis


def test_a_claim_with_no_basis_in_the_answer_is_admitted_without_one(store: KernelStore) -> None:
    assert _extract(store, _claim())["admitted"] == 1
    (held,) = commitments.claims(store, "ACME")
    assert held.basis is None
