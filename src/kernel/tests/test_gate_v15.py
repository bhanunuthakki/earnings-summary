"""gate-v15: actuals, guidance and estimates are admitted apart. A DCF run supports its own
assumptions, a labelled and anchored estimate is admitted and recorded, and nothing outside
those lanes is any looser than before. Synthetic issuers; no network, no LLM."""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import artifacts, dcf, drivers
from kernel.store import KernelStore
from kernel.tests import dcf_synthetic as synthetic

ENDS = ["2026-03-31", "2026-06-30", "2026-09-30"]
DAY = dt.date(2026, 11, 20)
MISCITED, UNCITED = "figure_not_in_cited_source", "uncited_figure"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    """ACME: revenue and its year-earlier base, a 90-day NPL ratio ([f:1]), a candidate fact
    ([f:2]), a call passage ([p:1]), revenue growth guidance and a price."""
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.begin()
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME"}])
    kernel.insert_rows(
        "documents",
        [{"id": 1, "issuer_id": 1, "kind": "sec_earnings_filing", "source": "sec_edgar"}],
    )
    kernel.insert_rows(
        "passages",
        [{"id": 1, "document_id": 1, "kind": "turn", "locator_json": "{}", "speaker": "CFO",
          "text": "We see revenue growth of 21% next quarter."}],
    )  # fmt: skip
    keys = ("fin:revenue", "fin:gross_profit", "fin:operating_income", "kpi:ACME:npl_90",
            "claim:calc:revenue_yoy")  # fmt: skip
    kernel.ensure_metrics([{"key": k, "family": "financial", "label": k} for k in keys])
    base: dict[str, Any] = {"issuer_id": 1, "document_id": 1, "dims_json": "{}"}
    base |= {"kind": "reported", "status": "admitted", "period_type": "Q3"}
    npl = base | {"metric_key": "kpi:ACME:npl_90", "period_end": ENDS[-1], "unit": "percent"}
    kernel.insert_one("facts", npl | {"id": 1, "value": 7.3})
    kernel.insert_one("facts", npl | {"id": 2, "value": 9.9, "status": "candidate"})
    quarters = {
        ("2025-06-30", "Q2"): 40e6, ("2025-09-30", "Q3"): 42e6,
        ("2026-06-30", "Q2"): 48e6, ("2026-09-30", "Q3"): 50.4e6,
    }  # fmt: skip
    for (end, kind), revenue in quarters.items():
        for metric, share in (("revenue", 1.0), ("gross_profit", 0.44), ("operating_income", 0.18)):
            kernel.insert_one(
                "facts",
                base
                | {"metric_key": f"fin:{metric}", "period_end": end, "period_type": kind}
                | {"value": revenue * share, "unit": "USD", "currency": "USD"},
            )
    kernel.insert_one(
        "facts",
        base
        | {"metric_key": "claim:calc:revenue_yoy", "period_end": "2026-12-31", "period_type": None}
        | {"dims_json": '{"made": "2026-09-30", "span": "quarter"}', "value": 21.0}
        | {"text_value": '{"comparator": "eq", "high": null, "low": 21.0, "span": "quarter"}'}
        | {"unit": "percent", "kind": "management_claim", "passage_id": 1}
        | {"extractor": "kernel.commitments", "captured_at": "2026-11-01T00:00:00+00:00"},
    )
    kernel.commit()
    kernel.add_series(
        [
            {"series_key": "price:ACME", "ticker": "ACME", "kind": "price", "value": 61.25,
             "observed_on": "2026-11-19", "period_end": None, "unit": "USD", "currency": "USD",
             "publisher": "test", "detail_json": None, "supersedes_id": None,
             "captured_at": "2026-11-19T00:00:00+00:00"}
        ]
    )  # fmt: skip
    yield kernel
    kernel.close()


def _run(store: KernelStore, engine: str, inputs: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """A saved DCF run: its cite and what it stores."""
    row = dcf.save(store, "ACME", engine, inputs, on="2026-11-19", source={"kind": "test"})
    return f"[s:{row['id']}]", json.loads(row["detail_json"])


REPORTED = artifacts.Reported(ENDS[-1])  # a readout of the September quarter


def _refused(
    store: KernelStore, body: str, reported: artifacts.Reported | None = REPORTED
) -> list[tuple[str, str]]:
    failures, _ = artifacts.check(store, body, require_case=False, reported=reported)
    return [(f.figure, f.reason) for f in failures]


def _estimates(
    store: KernelStore, body: str, reported: artifacts.Reported | None = REPORTED
) -> list[dict[str, object]]:
    _, found = artifacts.check(store, body, require_case=False, reported=reported)
    return [c for c in found if c.get("lane") == "forward_estimate"]


# --- lanes 1 and 2: as strict as before ---------------------------------------------------------


def test_outside_the_forward_lane_every_figure_still_needs_its_source(store: KernelStore) -> None:
    assert artifacts.GATE_VERSION == "gate-v15"
    assert _refused(store, "The 90-day NPL ratio was 7.3% [f:1].") == []
    for body, failure in (
        ("The NPL ratio was 7.3%.", ("7.3%", UNCITED)),
        ("The NPL ratio was 8.3% [f:1].", ("8.3%", MISCITED)),
        ("The NPL ratio could reach 9.0% [f:1].", ("9.0%", MISCITED)),  # supposed, not labelled
        ("Inference: the NPL ratio could reach 9.0% [f:1].", ("9.0%", MISCITED)),
        ("In this scenario: the NPL ratio reaches 9.0% [f:1].", ("9.0%", MISCITED)),
        ("Management guided to 25% growth [p:1].", ("25%", MISCITED)),
        ("## What changed\nThe stress scenario takes NPL to 9.0% [f:1].", ("9.0%", MISCITED)),
    ):
        assert _refused(store, body) == [failure], body
        assert _estimates(store, body) == [], body


def test_a_forecast_year_is_a_name_and_a_figure_beside_it_is_not() -> None:
    assert [f.text for f in artifacts.figures("Growth fades to 4.0% by Year-10.")] == ["4.0%"]
    for kept in ("last year 5 customers left", "Year 5% growth", "Year 5.2 million", "Year-11"):
        assert len(list(artifacts.figures(kept))) == 1, kept


# --- lane 3: the owner's model ------------------------------------------------------------------


def test_a_dcf_cite_supports_what_that_run_stores(store: KernelStore) -> None:
    cite, held = _run(store, "fcff", synthetic.FCFF)
    wacc, cases = held["outputs"]["wacc"], held["scenarios"]
    for true in (
        f"The owner's model takes core growth from 12% to 4.0% in Year-10 {cite}.",
        f"It assumes margins of 20.0% now and 28.0% later, or 0.28 as a decimal {cite}.",
        f"The discount rate is {wacc:.1%}, or {wacc * 1e4:.0f} bps, and terminal growth 3% {cite}.",
        f"The model ends on 14.0x EBITDA with $2.0 billion of cash and 500 million shares {cite}.",
        *(
            f"The {name} case is worth ${cases[name]['value_per_share']:.2f} a share {cite}."
            for name in ("bear", "base", "bull")
        ),
    ):
        assert _refused(store, true) == [], true
        assert _estimates(store, true) == [], true  # supported, so not an estimate of ours
    bull = cases["bull"]["value_per_share"]
    for false, figure in (
        (f"The owner's model assumes 13% core growth {cite}.", "13%"),
        (f"The discount rate is {wacc + 0.01:.1%} {cite}.", f"{wacc + 0.01:.1%}"),
        (f"The bull case is worth ${bull + 5:.2f} {cite}.", f"${bull + 5:.2f}"),
        (f"The model ends on 28x EBITDA {cite}.", "28x"),  # a margin is no multiple
        (f"The model ends at $14.00 a share {cite}.", "$14.00"),  # nor a multiple a price
        (f"The model assumes $12 million of growth {cite}.", "$12 million"),
        (f"The model assumes a 110% margin {cite}.", "110%"),  # a beta is no percent
    ):
        assert _refused(store, false) == [(figure, MISCITED)], false


def test_a_dcf_cite_supports_a_lenders_unit_economics(store: KernelStore) -> None:
    cite, held = _run(store, "platform_fcfe", synthetic.PLATFORM)
    for true in (
        f"The model starts at $10.00 of monthly revenue per active customer {cite}.",
        f"The model starts from 100 million customers growing 20% and slowing to 5% {cite}.",
        f"The cost of equity is 14.0% and terminal growth 4.0% {cite}.",
        f"The bear case is ${held['scenarios']['bear']['value_per_share']:.2f} a share {cite}.",
    ):
        assert _refused(store, true) == [], true
    for false, figure in (
        (f"The model starts at $12.50 of monthly revenue {cite}.", "$12.50"),
        (f"The cost of equity is 11.0% {cite}.", "11.0%"),
        # The yearly path is not a summary: its many numbers would support almost anything.
        (f"Customers reach {held['outputs']['rows'][4]['customers_m']:.1f} million {cite}.",
         f"{held['outputs']['rows'][4]['customers_m']:.1f} million"),
    ):  # fmt: skip
        assert _refused(store, false) == [(figure, MISCITED)], false


def test_an_assumption_told_as_a_result_is_refused(store: KernelStore) -> None:
    cite, _ = _run(store, "fcff", synthetic.FCFF)
    for conflated in (
        f"Core revenue grew 12% {cite}.",
        f"Core growth was 12% last quarter {cite}.",
        f"Management guided to 12% growth {cite}.",
        # Naming the model somewhere in the sentence excuses nothing.
        f"Core revenue grew 12%, as the owner's model assumed {cite}.",
        f"Core revenue grew 12% as the owner's model assumed {cite}.",
        f"As the base case assumed, core revenue grew 12% {cite}.",
        f"Core growth accelerated to 12%, in line with the owner's model {cite}.",
        f"Management guided to 12% growth, matching the base case {cite}.",
        f"Management's 12% growth guidance matches the base case {cite}.",
        f"The model was right that core revenue grew 12% {cite}.",
        # Nor is an assumption stated without saying whose it is.
        f"Core revenue growth of 12% {cite}.",
        f"The business model delivers 12% growth {cite}.",
        # A result set beside the model is a result, with or without a verb that says so.
        f"Q3 2026 core revenue growth of 12% supports the owner's model {cite}.",
        f"Core growth is 12%, and the owner's model agrees {cite}.",
        f"The owner's model agrees, and core growth is 12% {cite}.",
        f"The owner's model agrees: core growth is 12% {cite}.",
        f"The owner's model matches core growth of 12% {cite}.",
        f"In line with the owner's model, core growth of 12% {cite}.",
        f"The owner's model meets actual core growth of 12% {cite}.",
        f"The owner's model is on track with core growth of 12% {cite}.",
        f"The base case holds: core growth came in at 12% {cite}.",
        f"Management assumes 12% growth {cite}.",
        f"The owner's model takes 12% core growth last quarter {cite}.",
        # A run holds yearly assumptions, so none is of a quarter or of a year already reported.
        f"The owner's model puts Q3 2026 core growth at 12% {cite}.",
        f"The owner's model puts core growth at 12% this quarter {cite}.",
        f"The owner's model puts core growth at 12% in FY2025 {cite}.",
    ):
        for reported in (REPORTED, None):  # every caller is held to this
            assert _refused(store, conflated, reported) == [("12%", MISCITED)], conflated
        assert _estimates(store, conflated) == [], conflated
    for set_by_owner in (
        f"The owner's model was set at 12% core growth {cite}.",
        f"Core revenue grew, and the owner's model assumed 12% from here {cite}.",
        f"The owner's model assumes core revenue growth of 12% {cite}.",
        f"The owner's model, set on 2026-09-30, takes core growth from 12% to 4.0% {cite}.",
        f"The owner's model set on 2026-09-30 assumes 12% core growth {cite}.",
        f"In the owner's base case, core growth is 12% and fades to 4.0% {cite}.",
        f"The model's near-term core growth is 12% {cite}.",
        f"The least supported assumption is the 28.0% margin in Year-10 {cite}.",
        f"- **Owner's model:** 12% growth, 28.0% margins and a 14.0x multiple {cite}.",
        f"The owner's model assumes core growth of 12% against an NPL ratio of 7.3% in Q3 2026 "
        f"[f:1] {cite}.",
    ):
        for reported in (REPORTED, None):
            assert _refused(store, set_by_owner, reported) == [], set_by_owner


def test_a_table_gives_a_figure_to_the_model_only_by_its_titles(store: KernelStore) -> None:
    cite, _ = _run(store, "fcff", synthetic.FCFF)

    def table(head: str, label: str, column: str = "Value") -> str:
        return f"| {head} | {column} |\n| --- | --- |\n| {label} | 12% {cite} |"

    for conflated in (
        f"| Reported core revenue growth | 12% {cite} |",
        f"| Core revenue growth | 12% {cite} |",
        table("Metric", "Core revenue growth"),
        table("Metric", "Core revenue growth", "Historical Actuals"),
        table("Metric", "Core revenue growth", "Q3 2026"),
        table("Metric", "Core revenue growth", "2026-09-30"),
        # The model's name in one title does not excuse the other.
        table("Metric", "Reported core revenue growth", "Owner model"),
        table("Metric", "Core revenue grew", "Owner model"),
        table("Metric", "Management guidance", "Owner model"),
        table("Metric", "Owner model: core growth", "Company Guidance"),
        table("Metric", "Owner model: core growth", "Actual, FY2025"),
        table("Owner model", "Core revenue growth"),  # the heading of another column
        # A heading rules its own table only.
        table("Metric", "None", "Owner model").replace(f"12% {cite}", "n/a")
        + f"\n\n| Core revenue growth | 12% {cite} |",
    ):
        for reported in (REPORTED, None):
            assert _refused(store, conflated, reported) == [("12%", MISCITED)], conflated
    for owned in (
        table("Metric", "Core revenue growth", "Owner model"),
        table("Metric", "Owner model: core growth"),
        f"| Core growth, owner's model | 12% {cite} |",
    ):
        assert _refused(store, owned) == [], owned


def test_a_length_or_a_shape_is_no_multiple(store: KernelStore) -> None:
    cite, _ = _run(store, "platform_fcfe", synthetic.PLATFORM)
    assert _refused(store, f"The model ends on 15.0x earnings {cite}.") == []
    assert _refused(store, f"The model uses a beta of 1.5 {cite}.") == []
    for false in ("10.0x", "1.5x"):  # its years and its beta
        assert _refused(store, f"The model ends on {false} earnings {cite}.") == [(false, MISCITED)]
    cite, _ = _run(store, "fcff", synthetic.FCFF)
    for false in ("2.0x", "3.0x", "1.1x"):  # its curvature, consensus years and beta
        assert _refused(store, f"The model ends on {false} EBITDA {cite}.") == [(false, MISCITED)]


def test_a_typed_rate_the_run_did_not_use_supports_nothing(store: KernelStore) -> None:
    """With the CAPM switch on, each engine works its rate out and ignores the typed one."""
    for engine, inputs, typed, used in (
        ("platform_fcfe", synthetic.PLATFORM | {"derive_ke_capm": 1, "ke": 0.19}, "19.0%", "13.0%"),
        ("fintech_sotp", synthetic.FINTECH | {"derive_ke_capm": 1, "ke": 0.19}, "19.0%", "13.0%"),
        ("meli_sotp", synthetic.MELI | {"derive_capm": 1, "wacc": 0.19}, "19.0%", "11.2%"),
    ):
        cite, _ = _run(store, engine, inputs)
        assert _refused(store, f"The model's discount rate is {used} {cite}.") == [], engine
        wrong = f"The model's discount rate is {typed} {cite}."
        assert _refused(store, wrong) == [(typed, MISCITED)], engine
        table = drivers.section(store, "ACME", ENDS, as_of=DAY)
        assert f"{used} {cite}" in table and typed not in table, engine
    cite, _ = _run(store, "fcff", synthetic.FCFF | {"terminal_method": "Perpetuity"})
    assert _refused(store, f"The model ends on 14.0x EBITDA {cite}.") == [("14.0x", MISCITED)]


def test_only_a_dcf_run_supports_its_detail(store: KernelStore) -> None:
    price = store.series("price:ACME")[0]
    assert _refused(store, f"The share price is $61.25 [s:{price['id']}].") == []
    assert _refused(store, f"Growth is 12% [s:{price['id']}].") == [("12%", MISCITED)]


# --- lane 3: the analyst's own estimates --------------------------------------------------------

ANCHORED = (
    "Scenario: the 90-day NPL ratio was 7.3% [f:1]; if it rose to 9.0%, losses would pass the "
    "allowance."
)


@pytest.mark.parametrize(
    "body",
    [
        ANCHORED,
        "- **Scenario:** if the NPL ratio rose to 9.0% from 7.3% [f:1], losses would follow.",
        "Scenario: if the 90-day NPL ratio rose from the reported 7.3% [f:1] to 9.0%, it would bite.",
        "Estimate: FY28 NPL ratio of 9.0% against 7.3% today [f:1].",
        "**Estimate**: the NPL ratio was 7.3% [f:1] but could reach 9.0% by FY2028.",
        "Estimate: growth of 21% next quarter [p:1] could have slowed to 9.0% by June 2027.",
        # A year in progress supposes nothing by itself; "would" does, for a quarter still to come.
        "Estimate: the NPL ratio would reach 9.0% in Q4 2026 from 7.3% in Q3 2026 [f:1].",
        # A figure of a period still to come may be the subject.
        "Estimate: an NPL ratio of 9.0% in FY2028 would hurt, against 7.3% now [f:1].",
        "Estimate: Q4 2026 NPL of 9.0% would hurt, against 7.3% now [f:1].",
        "## Forward scenarios\nIn a stress, the NPL ratio would reach 9.0% from 7.3% [f:1].",
        "## Forecast & valuation drivers\n### Credit\nThe bear case takes NPL to 9.0% from 7.3% "
        "[f:1].",
        "## Valuation drivers\nA sensitivity: if NPL hit 9.0% against 7.3% [f:1], earnings would halve.",
    ],
)
def test_a_labelled_and_anchored_estimate_is_admitted_and_recorded(
    store: KernelStore, body: str
) -> None:
    assert _refused(store, body) == []
    (estimate,) = _estimates(store, body)  # the supported 7.3% is not one
    assert estimate["figure"] == "9.0%" and estimate["cite"] in {"[f:1]", "[p:1]"}
    # With no quarter named the lane is shut: that caller keeps no record of what it admits.
    assert _refused(store, body, None) == [("9.0%", MISCITED)]


@pytest.mark.parametrize(
    ("body", "failure"),
    [
        ("Estimate: the NPL ratio could reach 9.0%.", ("9.0%", UNCITED)),
        ("Estimate: revenue was $99 billion [f:1].", ("$99 billion", MISCITED)),
        ("Estimate: NPL could rise, and revenue was $99 billion [f:1].", ("$99 billion", MISCITED)),
        ("Scenario: at $99 billion, revenue was a record [f:1].", ("$99 billion", MISCITED)),
        ("Estimate: FY2024 revenue of $99 billion [f:1].", ("$99 billion", MISCITED)),
        ("Scenario: the NPL ratio was 8.3% [f:1]; it would then ease.", ("8.3%", MISCITED)),
        ("Estimate: revenue has grown 40% [f:1].", ("40%", MISCITED)),
        ("Scenario: management guided to 30% growth [f:1].", ("30%", MISCITED)),
        ("Estimate: consensus expects 30% growth [f:1].", ("30%", MISCITED)),
        ("## Forward scenarios\nRevenue grew 40% [f:1].", ("40%", MISCITED)),
        ("## Forward scenarios\nThe margin is 40% [f:1].", ("40%", MISCITED)),  # not labelled
        ("## Forward scenarios\nIn a stress, NPL would reach 9.0%.", ("9.0%", UNCITED)),
        # The lane is the sentence's, and the section's ends at the next heading.
        ("Scenario: losses would follow [f:1]. NPL would reach 9.0% [f:1].", ("9.0%", MISCITED)),
        ("## Forward scenarios\nNone.\n## What to watch\nA stress of 9.0% [f:1].",
         ("9.0%", MISCITED)),
        ("## Forecast accuracy\nA stress of 9.0% [f:1].", ("9.0%", MISCITED)),
    ],
)  # fmt: skip
def test_the_forward_lane_refuses_unanchored_and_historical_figures(
    store: KernelStore, body: str, failure: tuple[str, str]
) -> None:
    assert _refused(store, body) == [failure]
    assert _estimates(store, body) == []


@pytest.mark.parametrize(
    "claim",
    [
        # Told as a result, whatever the verb: nothing in the figure's own clause supposes it.
        "revenue growth accelerated to 40%",
        "revenue growth mushroomed to 40%",
        "revenue growth came to 40%",
        "revenue growth is 40%",
        "revenue growth of 40%",
        "NPL could rise, revenue growth accelerated to 40%",
        "NPL could rise after revenue growth spiked to 40%",
        "NPL could rise as revenue growth accelerated to 40%",
        "NPL could rise as revenue growth is 40%",
        "FY2028 revenue growth is 40%",
        "revenue growth accelerated to 40% if one leaves out currency",
        "growth that spiked to 40% could fade",
        # Of a period that had ended by the quarter reported (September 2026).
        "Q3 2026 revenue growth of 40%",
        "Q3 2026 revenue growth would be 40%",
        "revenue growth would be 40% in the third quarter of 2026",
        "revenue growth would be 40% in the first half of 2026",
        "revenue growth would be 40% for September 2026",
        "revenue growth would be 40% at 2026-09-30",
        "revenue growth would be 40% in FY2025",
        "FY2026 revenue growth of 40%",  # a year in progress: part of it is reported
        # Put as the baseline, or as someone else's figure.
        "growth would fade from 40%",
        "growth would fade from the reported 40%",
        "if the current 40% growth held",
        "growth would fade against 40% last year",
        "growth would fall short of management's 40%",
        "growth would match the 40% consensus",
        # An invented figure of today is the subject of the estimate, or stands beside it.
        "revenue growth of 40% would fade",
        "the record 40% margin could compress",
        "the 40% margin could compress in FY2028",
        "revenue growth of 40% would fade if rates rose",
        "40% is what a stress would do",
        "if the record 40% margin compressed",
        "a downturn would erode its 40% margin",
        "the shares would rerate given revenue growth of 40%",
        "the shares would rerate with revenue growth of 40%",
    ],
)
def test_the_forward_lane_refuses_what_is_not_supposed(store: KernelStore, claim: str) -> None:
    """Each sentence states a true baseline, so only the wording of the claim refuses it."""
    body = f"Estimate: {claim}; the NPL ratio was 7.3% [f:1]."
    assert _refused(store, body) == [("40%", MISCITED)]
    assert _estimates(store, body) == []


def test_a_count_held_today_is_no_estimate(store: KernelStore) -> None:
    body = "Estimate: its 40 million customers would churn; the NPL ratio was 7.3% [f:1]."
    assert _refused(store, body) == [("40 million", MISCITED)]


def test_an_estimate_states_its_baseline_as_the_source_does(store: KernelStore) -> None:
    for body, figures in (
        ("Scenario: if the NPL ratio rose to 9.0% from 8.3% [f:1], losses would follow.",
         ["9.0%", "8.3%"]),
        ("Estimate: the NPL ratio would reach 9.0% [f:1].", ["9.0%"]),
        # The 90 of the metric's name is no baseline, though the gate reads it as supported.
        ("Estimate: the 90-day NPL ratio would reach 9.0% [f:1].", ["9.0%"]),
        # One true figure does not excuse a false baseline beside it.
        ("Scenario: from 8.3% the NPL ratio would reach 9.0%, against 7.3% [f:1].", ["8.3%"]),
    ):  # fmt: skip
        assert _refused(store, body) == [(figure, MISCITED) for figure in figures], body


def test_a_reported_period_is_read_in_the_fiscal_calendar(store: KernelStore) -> None:
    """The artifact's quarter decides, not the day of the check. For a January year end, the
    October 2026 quarter is the third of fiscal 2027."""
    january = artifacts.Reported("2026-11-01", 1)  # a 52/53-week close in the first days
    for reported, period, admitted in (
        (REPORTED, "Q3 2026", False), (REPORTED, "Q4 2026", True), (REPORTED, "FY2026", True),
        (artifacts.Reported("2026-06-30"), "Q3 2026", True),
        (artifacts.Reported("2026-12-31"), "FY2026", False),
        (january, "Q3 FY2027", False), (january, "Q4 FY2027", True), (january, "FY2026", False),
        (january, "October 2026", False), (january, "November 2026", True),
    ):  # fmt: skip
        body = f"Estimate: {period} growth would be 40%; the NPL ratio was 7.3% [f:1]."
        assert _refused(store, body, reported) == ([] if admitted else [("40%", MISCITED)]), body


def test_save_reads_estimates_against_the_quarter_it_judges(store: KernelStore) -> None:
    body = "Estimate: Q4 2026 NPL would be 9.0% against 7.3% [f:1]."

    def saved(key: str, period_end: str, judged: str | None = None) -> bool:
        return artifacts.save(
            store, kind="pre_earnings_brief", ticker="ACME", period_end=period_end, body_md=body,
            input_sha256=key, verdict_period=judged,
        ).saved  # fmt: skip

    assert saved("a", ENDS[-1])
    assert saved("b", "2026-12-31", ENDS[-1])  # a brief written before the December print
    assert not saved("c", "2026-12-31")
    store.begin()
    store.set_fiscal_year_end(1, "0630")  # its fourth quarter of 2026 closed in June
    store.commit()
    assert not saved("d", ENDS[-1])


def test_only_a_usable_source_anchors_an_estimate(store: KernelStore) -> None:
    for cite, reason in (("[f:2]", "citation_candidate"), ("[f:999]", "unknown_citation"),
                         ("[s:999]", "unknown_citation"), ("[t:nope]", "unknown_citation")):  # fmt: skip
        body = f"Estimate: the NPL ratio could reach 9.0% {cite}."
        assert _refused(store, body) == [(cite, reason), ("9.0%", MISCITED)]
        assert _estimates(store, body) == []


def test_a_saved_artifact_keeps_its_estimates_on_record(store: KernelStore) -> None:
    result = artifacts.save(
        store,
        kind="research_memo",
        ticker="ACME",
        period_end=ENDS[-1],
        body_md=f"## Forward scenarios\n{ANCHORED}",
        input_sha256="abc",
    )
    assert result.saved and result.artifact_id is not None, result.failures
    row = store.artifact_by_id(result.artifact_id)
    assert row is not None and row["verification"] == "gate-v15"
    fact, estimate = json.loads(row["citations_json"])
    assert fact["cite"] == "[f:1]" and "lane" not in fact
    assert estimate == {
        "cite": "[f:1]",
        "lane": "forward_estimate",
        "label": "Scenario",
        "figure": "9.0%",
        "sentence": ANCHORED,
    }


# --- the code-written drivers section -----------------------------------------------------------


def _row(table: str, label: str) -> list[str]:
    (line,) = [row for row in table.splitlines() if row.startswith(f"| {label}")]
    return [cell.strip() for cell in line.strip("|").split("|")]


def test_the_drivers_section_bridges_actuals_and_guidance_to_the_owner_model(
    store: KernelStore,
) -> None:
    total = {k.replace("Core", "Total company"): v for k, v in synthetic.FCFF.items()}
    cite, held = _run(store, "fcff", {k: v for k, v in total.items() if ":New:" not in k})
    table = drivers.section(store, "ACME", ENDS, as_of=DAY)
    assert _refused(store, table) == [] and _estimates(store, table) == []
    model = table[table.index(drivers.MODEL_HEADING) :]
    for lane in (drivers.ACTUALS, drivers.GUIDANCE, drivers.OWNER):
        assert lane in model
    assert f"| {drivers.OWNER}: Year-10 |" in model
    growth = _row(model, "Revenue growth")
    assert re.fullmatch(r"20\.0% \[f:\d+\] \(2026-09-30\)", growth[1])
    assert re.fullmatch(r"2026-12-31: 21\.0% \[f:\d+\]", growth[2])
    assert growth[3:] == [f"12.0% {cite}", f"4.0% {cite}"]
    margin = _row(model, "Operating margin (the model's is before stock compensation)")
    assert margin[1].startswith("18.0% [f:") and margin[2] == "n/a"
    assert margin[3:] == [f"20.0% {cite}", f"28.0% {cite}"]
    rate = f"{held['outputs']['wacc'] * 100:.1f}% {cite}"
    assert _row(model, "Discount rate (WACC)")[1:] == ["n/a", "n/a", rate, rate]
    assert _row(model, "Terminal growth after the forecast")[-1] == f"3.0% {cite}"
    worth = [f"${held['scenarios'][k]['value_per_share']:.2f} {cite}" for k in ("bear", "bull")]
    values = _row(model, f"{drivers.OWNER} |")
    assert [values[1], values[3]] == worth and values[4].startswith("$61.25 [s:")
    assert "Market price (2026-11-19)" in model


def test_the_drivers_section_reads_a_lenders_model(store: KernelStore) -> None:
    cite, _ = _run(store, "platform_fcfe", synthetic.PLATFORM)
    model = drivers.section(store, "ACME", ENDS, as_of=DAY)
    assert _refused(store, model) == []
    assert _row(model, "Customer growth")[3:] == [f"20.0% {cite}", f"5.0% {cite}"]
    assert _row(model, "Monthly revenue per active customer")[3:] == [f"$10.00 {cite}", "n/a"]
    gross = _row(model[model.index(drivers.MODEL_HEADING) :], "Gross margin")
    assert gross[1].startswith("44.0% [f:") and gross[3:] == [f"45.0% {cite}", f"50.0% {cite}"]
    assert (
        _row(model, "Discount rate (cost of equity, used in place of WACC)")[3] == f"14.0% {cite}"
    )
    assert _row(model, "Terminal growth after the forecast")[-1] == f"4.0% {cite}"


LAST_YEAR = {  # what each engine's model holds for its last year, and after it
    "fcff": {"Revenue growth, New": "6.0%", "Multiple at the end of the forecast": "14.0x",
             "Terminal growth after the forecast": "3.0%"},
    "meli_sotp": {"Payments revenue growth": "6.0%", "Credit margin after losses": "18.0%",
                  "Operating multiple at the end of the forecast": "15.0x",
                  "Terminal growth after the forecast (credit business only": "4.0%",
                  "Discount rate, credit book": "15.0%"},
    "platform_fcfe": {"Customer growth": "5.0%", "Return on equity after the forecast": "25.0%",
                      "Terminal growth after the forecast": "4.0%"},
    "bank_excess_return": {"Loan book growth": "7.0%", "Net interest margin": "9.0%",
                           "Discount rate (cost of equity": "12.5%",
                           "Terminal growth after the forecast": "5.0%"},
    "onon_economic_fcff": {"Revenue growth": "10.0%", "EBITDA margin": "22.0%",
                           "Terminal growth after the forecast": "3.0%"},
    "holdco_sotp": {}, "fintech_sotp": {},  # sums of parts: no terminal growth to show
}  # fmt: skip


@pytest.mark.parametrize(
    ("engine", "inputs"),
    [
        ("fcff", synthetic.FCFF),
        # A stale input of the same kind, which the engine never reads.
        ("meli_sotp", synthetic.MELI | {"g_term": 0.02}),
        ("platform_fcfe", synthetic.PLATFORM),
        ("bank_excess_return", synthetic.BANK),
        ("onon_economic_fcff", synthetic.ONON),
        ("holdco_sotp", synthetic.HOLDCO),
        ("fintech_sotp", synthetic.FINTECH),
    ],
)
def test_every_engine_shows_the_values_it_used(
    store: KernelStore, engine: str, inputs: dict[str, Any]
) -> None:
    cite, _ = _run(store, engine, inputs)
    table = drivers.section(store, "ACME", ENDS, as_of=DAY)
    model = table[table.index(drivers.MODEL_HEADING) :]
    for label, value in LAST_YEAR[engine].items():
        assert _row(model, label)[-1] == f"{value} {cite}", label
    assert ("Terminal growth" in model) == bool(LAST_YEAR[engine])


def test_a_growth_rate_the_engine_never_reads_supports_nothing(store: KernelStore) -> None:
    cite, _ = _run(store, "meli_sotp", synthetic.MELI | {"g_term": 0.022})
    assert _refused(store, f"The model's terminal growth is 4.0% {cite}.") == []
    assert _refused(store, f"The model's terminal growth is 2.2% {cite}.") == [("2.2%", MISCITED)]


@pytest.mark.parametrize(
    ("engine", "inputs"),
    [
        ("fcff", synthetic.FCFF),
        ("fcff", synthetic.FCFF | {"terminal_method": "Perpetuity"}),
        ("fcff", synthetic.FCFF | {"seg:Cloud_365:base": 9.0, "seg:Cloud_365:near": 0.1,
                                   "seg:Cloud_365:term": -0.02}),
        ("meli_sotp", synthetic.MELI),
        ("platform_fcfe", synthetic.PLATFORM),
        ("bank_excess_return", synthetic.BANK),
        ("holdco_sotp", synthetic.HOLDCO),
        ("fintech_sotp", synthetic.FINTECH),
        ("onon_economic_fcff", synthetic.ONON),
        ("legacy_value", {"value_per_share": 50.0, "bear": 40.0, "bull": 65.0}),
    ],
)  # fmt: skip
def test_every_engine_shows_all_its_rows_in_plain_english(
    store: KernelStore, engine: str, inputs: dict[str, Any]
) -> None:
    _run(store, engine, inputs)
    table = drivers.section(store, "ACME", ENDS, as_of=DAY)
    assert _refused(store, table) == []
    text = artifacts._CITE.sub("", table[table.index(drivers.MODEL_HEADING) :])  # pyright: ignore[reportPrivateUsage]
    for internal in ("_", "seg:", "fcff", "fcfe", "sotp", "kernel", "engine", "stored"):
        assert internal not in text.lower(), internal
    model = drivers.owner_model(store, "ACME")
    assert model is not None and set(model.values) == {"bear", "base", "bull"}
    for label, *_ in model.paths:  # the gate dropped none of them
        assert f"| {label} |" in table, label
