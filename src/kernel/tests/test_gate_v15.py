"""gate-v15: actuals, guidance and estimates are admitted apart. A DCF run supports its own
assumptions, a figure marked ``[e:estimate]`` or ``[e:scenario]`` is admitted and recorded, and
every figure without that token needs its source. Synthetic issuers; no network, no LLM."""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import artifacts, ask, dcf, drivers, loop, modeleval, reader, valuation
from kernel.store import KernelStore
from kernel.tests import dcf_synthetic as synthetic

ENDS = ["2026-03-31", "2026-06-30", "2026-09-30"]
DAY = dt.date(2026, 11, 20)
MISCITED, UNCITED = "figure_not_in_cited_source", "uncited_figure"
OUTSIDE, UNANCHORED = "estimate_outside_forward_section", "estimate_without_baseline"
ENDED, STRAY = "estimate_of_ended_period", "estimate_marks_no_figure"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    """ACME: revenue and its year-earlier base, a 90-day NPL ratio ([f:1]), a loss allowance
    ([f:2]), a candidate fact ([f:3]), a call passage ([p:1]), revenue growth guidance and a
    price."""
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
            "fin:loan_loss_allowance", "claim:calc:revenue_yoy")  # fmt: skip
    kernel.ensure_metrics([{"key": k, "family": "financial", "label": k} for k in keys])
    base: dict[str, Any] = {"issuer_id": 1, "document_id": 1, "dims_json": "{}"}
    base |= {"kind": "reported", "status": "admitted", "period_type": "Q3"}
    npl = base | {"metric_key": "kpi:ACME:npl_90", "period_end": ENDS[-1], "unit": "percent"}
    kernel.insert_one("facts", npl | {"id": 1, "value": 7.3})
    allowance = {"metric_key": "fin:loan_loss_allowance", "period_end": ENDS[-1], "unit": "USD"}
    kernel.insert_one("facts", base | allowance | {"id": 2, "value": 2.1e9, "currency": "USD"})
    kernel.insert_one("facts", npl | {"id": 3, "value": 9.9, "status": "candidate"})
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
    kernel.add_series([_series("price:ACME", "price", 61.25, "USD")])
    yield kernel
    kernel.close()


def _series(key: str, kind: str, value: float, unit: str) -> dict[str, Any]:
    return {
        "series_key": key, "ticker": "ACME", "kind": kind, "value": value, "unit": unit,
        "observed_on": "2026-11-19", "period_end": None, "publisher": "test", "currency": "USD",
        "detail_json": None, "supersedes_id": None, "captured_at": "2026-11-19T00:00:00+00:00",
    }  # fmt: skip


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


def _estimates(store: KernelStore, body: str) -> list[dict[str, object]]:
    _, found = artifacts.check(store, body, require_case=False, reported=REPORTED)
    return [c for c in found if c.get("lane") == "analyst_estimate"]


# --- lanes 1 and 2: as strict as before ---------------------------------------------------------


def test_every_figure_without_a_token_needs_its_source(store: KernelStore) -> None:
    assert artifacts.GATE_VERSION == "gate-v15"
    assert _refused(store, "The 90-day NPL ratio was 7.3% [f:1].") == []
    for body, failure in (
        ("The NPL ratio was 7.3%.", ("7.3%", UNCITED)),
        ("The NPL ratio was 8.3% [f:1].", ("8.3%", MISCITED)),
        ("Inference: the NPL ratio could reach 9.0% [f:1].", ("9.0%", MISCITED)),
        ("Management guided to 25% growth [p:1].", ("25%", MISCITED)),
        # Neither a label, a forward heading nor a "would" stands in for the token.
        ("Scenario: the NPL ratio would reach 9.0% [f:1].", ("9.0%", MISCITED)),
        ("Estimate: FY28 NPL ratio of 9.0% against 7.3% [f:1].", ("9.0%", MISCITED)),
        ("## Forward scenarios\nIn a stress, NPL would reach 9.0% [f:1].", ("9.0%", MISCITED)),
        ("## Forward scenarios\nIn a stress, NPL would reach 9.0%.", ("9.0%", UNCITED)),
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
        f"| Core revenue growth | 12% {cite} |",
    ):
        for reported in (REPORTED, None):  # every caller
            assert _refused(store, true, reported) == [], true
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


@pytest.mark.parametrize("consensus", [0.15, 15.0])
def test_each_figure_finds_its_own_source_among_the_cites(
    store: KernelStore, consensus: float
) -> None:
    """Round 3, finding 2: "consensus of" beside the model's figure does not taint it."""
    model, _ = _run(store, "fcff", synthetic.FCFF)
    unit = "ratio" if consensus < 1 else "percent"
    row = _series("consensus:ACME:growth_fy:2027-12-31", "consensus", consensus, unit)
    street = f"[s:{store.add_series([row])[0]}]"
    said = "The owner's model assumes 12% core growth against consensus of 15%"
    assert _refused(store, f"{said} {model} {street}.") == []
    assert _refused(store, f"{said} {model}.") == [("15%", MISCITED)]
    assert _refused(store, f"{said} {street}.") == [("12%", MISCITED)]
    mixed = f"{said}, with NPL at 7.3% and guidance of 21% {model} {street} [f:1] [p:1]."
    assert _refused(store, mixed) == []
    assert _refused(store, mixed.replace("7.3%", "8.3%")) == [("8.3%", MISCITED)]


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

STRESS = (
    "Scenario: the 90-day NPL ratio was 7.3% [f:1]; if it rose to 9.0% [e:scenario], losses would "
    "exceed the allowance of $2.1 billion."
)
SOURCED = STRESS.replace("$2.1 billion", "$2.1 billion [f:2]")


def test_an_actual_beside_a_marked_estimate_still_needs_its_source(store: KernelStore) -> None:
    """Round 3, finding 1: the allowance is a reported figure, whatever the clause supposes."""
    assert _refused(store, STRESS) == [("$2.1 billion", MISCITED)]
    assert _refused(store, SOURCED) == []
    (estimate,) = _estimates(store, SOURCED)
    assert estimate["figure"] == "9.0%" and estimate["kind"] == "scenario"
    wrong = SOURCED.replace("$2.1 billion", "$3.1 billion")
    assert _refused(store, wrong) == [("$3.1 billion", MISCITED)]
    for actual in (
        "losses would exceed the prior peak of 8.5%",
        "losses would double the historical average of 4.5%",
        "capital would fall below the regulatory minimum of 10.5%",
        "its 40% margin could compress",
        "growth of 40% would fade",
        "growth accelerated to 40%",
    ):
        (figure,) = re.findall(r"[\d.]+%", actual)
        for body in (
            f"Scenario: from 7.3% [f:1], NPL could reach 9.0% [e:scenario] and {actual}.",
            f"## Forward scenarios\nFrom 7.3% [f:1], NPL could reach 9.0% [e:scenario]; {actual}.",
        ):
            assert _refused(store, body) == [(figure, MISCITED)], body


@pytest.mark.parametrize(
    ("body", "figures"),
    [
        (SOURCED, ["9.0%"]),
        ("- **Scenario:** if NPL rose to **9.0%** [e:scenario] from 7.3% [f:1], losses follow.",
         ["9.0%"]),
        ("**Estimate**: FY28 NPL of 9.0%[e:estimate] against 7.3% today [f:1].", ["9.0%"]),
        ("Estimate: 50 million [e:estimate] customers by FY2028; growth of 21% [p:1].",
         ["50 million"]),
        ("Scenario: NPL would be 9.0%-10.5% [e:scenario] against 7.3% [f:1].", ["9.0%", "10.5%"]),
        ("Scenario: losses would be $3-4 billion [e:scenario] against $2.1 billion [f:2].",
         ["$3", "4 billion"]),
        ("## Forward scenarios\nIn a stress, NPL would reach 9.0% [e:scenario] from 7.3% [f:1].",
         ["9.0%"]),
        ("## Forecast\n### Credit\nWe expect NPL of 9.0% [e:estimate] against 7.3% [f:1].",
         ["9.0%"]),
        ("## Forecast & valuation drivers\nFY2028 NPL of 9.0% [e:estimate] against 7.3% [f:1].",
         ["9.0%"]),
        # Under a forward heading the baseline may be in the sentence before, on the same line.
        ("## Valuation drivers\nNPL was 7.3% [f:1]. It could reach 9.0% [e:estimate].", ["9.0%"]),
        ("## Forward scenarios\n| Case | Now | FY2028 |\n| --- | --- | --- |\n"
         "| Stress | 7.3% [f:1] | 9.0% [e:scenario] |", ["9.0%"]),
    ],
)  # fmt: skip
def test_a_marked_and_anchored_estimate_is_admitted_and_recorded(
    store: KernelStore, body: str, figures: list[str]
) -> None:
    assert _refused(store, body) == []
    found = _estimates(store, body)
    assert [e["figure"] for e in found] == figures
    assert all(e["cite"] and f"[e:{e['kind']}]" in str(e["sentence"]) for e in found)
    # A caller that keeps no record of what it admits takes none.
    assert _refused(store, body, None) == [(f, "estimate_not_recorded") for f in figures]


@pytest.mark.parametrize(
    ("body", "failures"),
    [
        ("Scenario: the NPL ratio could reach 9.0% [e:scenario].", [("9.0%", UNANCHORED)]),
        ("## Forward scenarios\nNPL could reach 9.0% [e:scenario].\nIt was 7.3% [f:1].",
         [("9.0%", UNANCHORED)]),
        ("The NPL ratio was 7.3% [f:1] and could reach 9.0% [e:scenario].", [("9.0%", OUTSIDE)]),
        ("Scenario: it was 7.3% [f:1]. NPL could reach 9.0% [e:scenario].", [("9.0%", OUTSIDE)]),
        ("## Forward scenarios\nNone.\n## What to watch\nNPL of 9.0% [e:scenario], not 7.3% [f:1].",
         [("9.0%", OUTSIDE)]),
        ("## Forecast accuracy\nNPL of 9.0% [e:estimate], not 7.3% [f:1].", [("9.0%", OUTSIDE)]),
        ("Scenario: NPL of 9.0% [e:bogus] against 7.3% [f:1].",
         [("[e:bogus]", "unknown_citation"), ("9.0%", MISCITED)]),
        # The token marks the figure straight before it and no other.
        ("Scenario: NPL of 9.0% of loans [e:scenario] against 7.3% [f:1].",
         [("[e:scenario]", STRAY), ("9.0%", MISCITED)]),
        ("Scenario: NPL was 7.3% [f:1] [e:scenario].", [("[e:scenario]", STRAY)]),
        ("Scenario: NPL would be 9.0% or 10.5% [e:scenario] against 7.3% [f:1].",
         [("9.0%", MISCITED)]),
        # "8.3% to 9.0%" may start from an actual, so its first figure is not taken as marked.
        ("Scenario: NPL could go from 8.3% to 9.0% [e:scenario], not 7.3% [f:1].",
         [("8.3%", MISCITED)]),
    ],
)  # fmt: skip
def test_an_estimate_out_of_place_is_refused(
    store: KernelStore, body: str, failures: list[tuple[str, str]]
) -> None:
    assert _refused(store, body) == failures


def test_only_a_usable_source_anchors_an_estimate(store: KernelStore) -> None:
    for cite, reason in (("[f:3]", "citation_candidate"), ("[f:999]", "unknown_citation"),
                         ("[s:999]", "unknown_citation"), ("[t:nope]", "unknown_citation")):  # fmt: skip
        body = f"Estimate: the NPL ratio could reach 9.0% [e:estimate] {cite}."
        assert _refused(store, body) == [(cite, reason), ("9.0%", UNANCHORED)]


@pytest.mark.parametrize(
    ("claim", "admitted"),
    [
        ("Q3 2026 growth was 40% [e:estimate]", False),
        ("in Q3 2026, growth was 40% [e:estimate]", False),
        ("In the third quarter of 2026, as rates rose, growth was 40% [e:estimate]", False),
        ("Q3 2026: growth of 40% [e:estimate]", False),
        ("if last year's slump recurs, growth could be 40% [e:estimate]", True),
        ("growth was 40% [e:estimate] in the third quarter of 2026", False),
        ("growth was 40% [e:estimate] for September 2026", False),
        ("growth was 40% [e:estimate] at 2026-09-30", False),
        ("growth was 40% [e:estimate] in FY2025", False),
        ("growth last quarter was 40% [e:estimate]", False),
        ("the Q3 2026 90-day ratio was 40% [e:estimate]", False),
        ("the Q3 2026 ratio was 40%-45% [e:estimate]", False),
        ("growth would be 40% [e:estimate] in Q4 2026", True),
        ("growth would be 40% [e:estimate] in FY2026", True),  # a year in progress
        ("after a weak Q3 2026, growth could reach 40% [e:estimate] in FY2028", True),
        ("growth would be 40% [e:estimate], up from Q3 2026", True),
        ("growth would be 40% [e:estimate] above last year", True),
        ("growth reaches 40% [e:estimate] in the last year of the forecast", True),
    ],
)
def test_an_estimate_is_of_no_period_already_reported(
    store: KernelStore, claim: str, admitted: bool
) -> None:
    body = f"Estimate: {claim}; the NPL ratio was 7.3% in Q3 2026 [f:1]."
    refused = {reason for _, reason in _refused(store, body)}
    assert refused == (set() if admitted else {ENDED})


@pytest.mark.parametrize(
    ("claim", "admitted"),
    [
        # A quarter with no year is read against the reported one (Q3 2026).
        ("Q3 growth was 40% [e:estimate]", False),
        ("Q3 growth of 40% [e:estimate]", False),
        ("Q3 growth would be 40% [e:estimate]", False),
        ("third-quarter growth would be 40% [e:estimate]", False),
        ("in Q3, growth of 40% [e:estimate]", False),
        ("growth of 40% [e:estimate] in the second quarter", False),
        ("H1 growth of 40% [e:estimate]", False),
        ("Q3 growth in 2026 would be 40% [e:estimate]", False),
        ("Q4 growth would be 40% [e:estimate]", True),
        ("Q1 growth would be 40% [e:estimate]", True),  # the next one
        ("in Q1, growth would be 40% [e:estimate]", True),
        ("Q3 growth next year would be 40% [e:estimate]", True),
        ("Q3 growth could reach 40% [e:estimate] in 2027", True),
        ("growth would be 40% [e:estimate], up from Q3", True),
        ("growth would be 40% [e:estimate] above Q3", True),
        # Nine months, or the year to date, end with a quarter.
        ("growth in the first nine months of 2026 would be 40% [e:estimate]", False),
        ("for the first nine months of fiscal 2026, growth of 40% [e:estimate]", False),
        ("growth of 40% [e:estimate] in the first nine months", False),
        ("growth of 40% [e:estimate] in the nine months ended 2026-09-30", False),
        ("in the nine months ended September 2026, growth of 40% [e:estimate]", False),
        ("growth for the nine months ended in September of 40% [e:estimate]", False),
        ("growth of 40% [e:estimate] in the first three quarters of 2026", False),
        ("year-to-date growth of 40% [e:estimate]", False),
        ("growth in the first nine months of 2027 would be 40% [e:estimate]", True),
        ("growth over the next nine months would be 40% [e:estimate]", True),
        # No period at all, but told as a result.
        ("revenue was $99B [e:estimate]", False),
        ("the company reported revenue of $99B [e:estimate]", False),
        ("as rates could rise, margins fell to 40% [e:estimate]", False),
        ("$99B [e:estimate] was the revenue", False),
        ("revenue of $99B [e:estimate]", False),  # nothing looks ahead
        ("if rates fell, growth reached 40% [e:estimate]", True),
        ("if losses hit $2.1 billion [f:2] and growth fell to 40% [e:estimate], cash would too", True),
        ("were growth to reach 40% [e:estimate], losses would shrink", True),
        ("growth reached 40% [e:estimate] by FY2028", True),
        ("by FY2028, as rates fell, growth reached 40% [e:estimate]", True),
        ("twice the reported growth would be 40% [e:estimate]", True),
        ("twice the reported growth is 40% [e:estimate]", False),
        # An earlier period as a yardstick dates nothing.
        ("a repeat of the 2020 recession would take growth to 40% [e:estimate]", True),
        ("growth would hit 40% [e:estimate] in a repeat of the deep recession of 2020", True),
        ("a 2020-style recession would take growth to 40% [e:estimate]", True),
        ("a shock like 2020 would take growth to 40% [e:estimate]", True),
        ("a repeat of the 2020 recession took growth to 40% [e:estimate]", False),
        ("growth in the 2020 recession would be 40% [e:estimate]", False),
    ],
)  # fmt: skip
def test_an_estimate_is_no_result_in_other_words(
    store: KernelStore, claim: str, admitted: bool
) -> None:
    """Round 4, finding 3."""
    for label in ("Estimate:", "- **Estimate:**"):
        refused = {reason for _, reason in _refused(store, f"{label} {claim}; NPL is 7.3% [f:1].")}
        assert refused == (set() if admitted else {ENDED}), label


def test_the_four_claims_of_round_4(store: KernelStore) -> None:
    baseline = "the NPL ratio was 7.3% [f:1]"
    for body, failures in (
        (f"Estimate: Q3 growth was 40% [e:estimate]; {baseline}.", [("40%", ENDED)]),
        (f"Estimate: growth in the first nine months of 2026 was 40% [e:estimate]; {baseline}.",
         [("40%", ENDED)]),
        (f"Estimate: revenue was $99B [e:estimate]; {baseline}.", [("$99B", ENDED)]),
        ("Scenario: a repeat of the 2020 recession would take NPL to 9.0% [e:scenario] from 7.3% "
         "[f:1].", []),
    ):  # fmt: skip
        assert _refused(store, body) == failures, body


@pytest.mark.parametrize(
    ("claim", "refused"),
    [
        # A "could" after "and" is of another verb, and supposes nothing of the figure.
        ("revenue was $99B [e:estimate] and could keep growing", ["$99B"]),
        ("Q2 growth was 40% [e:estimate] and should slow", ["40%"]),
        ("H1 margin was 40% [e:estimate] and should stabilize", ["40%"]),
        ("in Q2, growth was 40% [e:estimate] and should slow", ["40%"]),
        ("$99B [e:estimate] was the revenue and could grow", ["$99B"]),
        ("Q3 growth was 40% [e:estimate] and next year should be slower", ["40%"]),
        ("TTM revenue hit $99B [e:estimate] and margins expanded to 40% [e:estimate]",
         ["$99B", "40%"]),
        ("if rates stayed flat, Q4 margin would reach 40% [e:estimate]", []),
        ("Q1 growth would be 40% [e:estimate] and should slow", []),
        # "Next year" dates the quarter it stands beside, on either side of the figure.
        ("growth would be 40% [e:estimate] in Q3 next year", []),
        ("growth of 40% [e:estimate] in the third quarter of next year", []),
        ("growth of 40% [e:estimate] in next year's Q3", []),
        # Periods that have ended by their name.
        ("TTM growth of 40% [e:estimate]", ["40%"]),
        ("growth of 40% [e:estimate] over the trailing twelve months", ["40%"]),
        ("trailing-twelve-month growth of 40% [e:estimate]", ["40%"]),
        ("growth of 40% [e:estimate] in the latest quarter", ["40%"]),
        ("growth would be 40% [e:estimate], up from the latest quarter", []),
        *((f"the margin {verb} 40% [e:estimate]", ["40%"]) for verb in (
            "expanded to", "accelerated to", "hit", "jumped to", "improved to", "averaged",
            "generated", "delivered", "came to", "stood at")),
        # The same words as a noun, an infinitive or an adjective, with what looks ahead.
        ("a hit to capital of 40% [e:estimate] would follow", []),
        ("a $99B [e:estimate] hit would halve capital", []),
        ("we expect growth to hit 40% [e:estimate]", []),
        ("an accelerated buyback of $99B [e:estimate] would follow", []),
        ("an accelerated buyback of $99B [e:estimate]", ["$99B"]),
    ],
)  # fmt: skip
def test_only_words_that_govern_an_estimate_suppose_it(
    store: KernelStore, claim: str, refused: list[str]
) -> None:
    """Round 5."""
    body = f"Estimate: {claim}; the NPL ratio was 7.3% [f:1]."
    assert _refused(store, body) == [(figure, ENDED) for figure in refused]


def test_a_scenario_may_suppose_its_figure_after_it(store: KernelStore) -> None:
    """Round 6, finding 1."""
    for body in (
        "Scenario: a stress in which NPL rose to 9.0% [e:scenario] would push losses past the "
        "allowance of $2.1 billion [f:2].",
        "Estimate: Q1 growth of 40% [e:estimate] would lift margins; NPL was 7.3% [f:1].",
        "Scenario: NPL of 9.0% [e:scenario] against 7.3% today [f:1] would wipe out the profit.",
        "Scenario: under a severe stress with NPL at 9.0% [e:scenario], losses would exceed the "
        "allowance of $2.1 billion [f:2].",
    ):
        assert _refused(store, body) == [], body


@pytest.mark.parametrize(
    "claim",
    [
        *(f"revenue {verb} $99B [e:estimate]" for verb in (
            "surged to", "contracted to", "narrowed to", "widened to", "slowed to", "doubled to",
            "amounted to", "has grown to", "is", "beat the forecast of", "beat forecasts at")),
        "LTM growth of $99B [e:estimate]",
        "LTM revenue would be $99B [e:estimate]",
        "last twelve months revenue was $99B [e:estimate]",
        "revenue would be $99B [e:estimate] over the last twelve months",
        "revenue would be $99B [e:estimate] in the past four quarters",
        "most recent quarter revenue hit $99B [e:estimate]",
        "the most recent fiscal year would show $99B [e:estimate]",
        # What looks ahead in the sentence is of another statement.
        "revenue was $99B [e:estimate] and FY2028 should be better",
        "revenue was $99B [e:estimate] while margins could slip",
        "revenue was $99B [e:estimate], which could slow",
        "revenue was $99B [e:estimate] ahead of FY2028",
        "margins could slip and revenue was $99B [e:estimate]",
        "growth could slow after revenue hit $99B [e:estimate]",
        "FY2028 looks strong and revenue was $99B [e:estimate]",
        "FY2028 looks strong, revenue was $99B [e:estimate]",
        "if rates rise margins may slip, but revenue was $99B [e:estimate]",
        "a stress in which revenue was $99B [e:estimate]",  # and no "would"
        "Q4 revenue was $99B [e:estimate]",  # of last year, for all it says
    ],
)  # fmt: skip
def test_an_estimate_that_nothing_looks_ahead_for_is_refused(
    store: KernelStore, claim: str
) -> None:
    """Round 6, finding 2: no list of verbs decides it."""
    body = f"Estimate: {claim}; the NPL ratio was 7.3% [f:1]."
    assert _refused(store, body) == [("$99B", ENDED)]


def test_the_six_claims_of_round_6(store: KernelStore) -> None:
    for claim, figure in (
        ("revenue surged to $99B", "$99B"),
        ("margins contracted to 40%", "40%"),
        ("revenue amounted to $99B", "$99B"),
        ("LTM growth of 40%", "40%"),
        ("last twelve months revenue was $99B", "$99B"),
        ("most recent quarter margin hit 40%", "40%"),
    ):
        body = f"Estimate: {claim} [e:estimate]; the NPL ratio was 7.3% [f:1]."
        assert _refused(store, body) == [(figure, ENDED)], body


@pytest.mark.parametrize(
    "claim",
    [
        "revenue grows to $99B [e:estimate] by 2028",
        "by FY2028, as rates fall, revenue grows to $99B [e:estimate]",
        "revenue of $99B [e:estimate] next year",
        "over the next twelve months, revenue of $99B [e:estimate]",
        "NTM revenue of $99B [e:estimate]",
        "Year 10 revenue of $99B [e:estimate]",
        "terminal value of $99B [e:estimate]",
        "the model projects revenue of $99B [e:estimate]",
        "our forecast is $99B [e:estimate]",
        "we assume that revenue reaches $99B [e:estimate]",
        "losses would double if rates rose and revenue fell to $99B [e:estimate]",
        "a recession would raise defaults and push losses to $99B [e:estimate]",
        "losses would climb, taking them to $99B [e:estimate]",
        "revenue may go as high as $99B [e:estimate]",
        "revenue would be between $98B [e:estimate] and $99B [e:estimate]",
        "from 7.3% [f:1], NPL could rise and losses would be $99B [e:estimate]",
        "revenue would rise from $2.1 billion [f:2] to $99B [e:estimate]",
        "in a downside case, revenue would be $99B [e:estimate]",
        "Q4 revenue would be $99B [e:estimate]",
    ],
)
def test_an_estimate_that_looks_ahead_is_admitted(store: KernelStore, claim: str) -> None:
    assert _refused(store, f"Estimate: {claim}; the NPL ratio was 7.3% [f:1].") == []


def test_a_quarter_with_no_year_is_read_in_the_fiscal_calendar(store: KernelStore) -> None:
    january = artifacts.Reported("2026-11-01", 1)  # its third quarter closed in October
    december = artifacts.Reported("2026-12-31")
    for reported, claim, admitted in (
        (january, "Q3 growth would be", False), (january, "Q4 growth would be", True),
        (january, "growth in the first nine months of fiscal 2027 would be", False),
        (artifacts.Reported("2026-06-30"), "first nine months growth would be", True),
        (december, "Q4 growth would be", False), (december, "Q1 growth would be", True),
        (december, "Q1 growth of", False),  # the writer names the year
    ):  # fmt: skip
        body = f"Estimate: {claim} 40% [e:estimate]; NPL is 7.3% [f:1]."
        assert _refused(store, body, reported) == ([] if admitted else [("40%", ENDED)]), body


def test_the_period_of_a_baseline_is_not_the_estimates(store: KernelStore) -> None:
    for body in (
        "Scenario: NPL was 7.3% in Q3 [f:1] and could hit 9.0% [e:scenario].",
        "Scenario: NPL was 7.3% in Q3 and could hit 9.0% [e:scenario] [f:1].",
        "Scenario: NPL was 7.3% in the nine months ended September 2026 and could hit 9.0% "
        "[e:scenario] [f:1].",
        "Scenario: NPL was 7.3% in Q3 2026 [f:1] and could hit 9.0% [e:scenario].",
        "Scenario: NPL was 7.3% in Q3 2026 and could hit 9.0% [e:scenario] [f:1].",
        "Scenario: NPL would reach 9.0% [e:scenario] in Q4 2026 from 7.3% in Q3 2026 [f:1].",
        "Scenario: from 7.3% (Q3 2026) to 9.0% [e:scenario] by FY2028 [f:1].",
    ):
        assert _refused(store, body) == [], body


def test_a_table_title_dates_the_estimates_under_it(store: KernelStore) -> None:
    def table(column: str, label: str = "NPL ratio") -> str:
        return (
            f"## Forward scenarios\n| Metric | Now | {column} |\n| --- | --- | --- |\n"
            f"| {label} | 7.3% [f:1] | 9.0% [e:scenario] |"
        )

    for ahead in ("FY2028", "Q4", "Repeat of 2020", "Stress", "Bear", "Year 10", "Next year"):
        assert _refused(store, table(ahead)) == [], ahead
    assert _refused(store, table("Level")) == [("9.0%", ENDED)]  # nothing looks ahead
    assert _refused(store, table("Q3")) == [("9.0%", ENDED)]
    for dated in (table("Q3 2026"), table("Stress", "Q3 2026 NPL ratio")):
        assert _refused(store, dated) == [("9.0%", ENDED)], dated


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
        body = f"Estimate: {period} growth would be 40% [e:estimate]; NPL was 7.3% [f:1]."
        assert _refused(store, body, reported) == ([] if admitted else [("40%", ENDED)]), body


def test_save_reads_estimates_against_the_quarter_it_judges(store: KernelStore) -> None:
    body = "Estimate: Q4 2026 NPL would be 9.0% [e:estimate] against 7.3% [f:1]."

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


def test_a_saved_artifact_keeps_its_estimates_on_record(store: KernelStore) -> None:
    result = artifacts.save(
        store,
        kind="research_memo",
        ticker="ACME",
        period_end=ENDS[-1],
        body_md=f"## Forward scenarios\n{SOURCED}",
        input_sha256="abc",
    )
    assert result.saved and result.artifact_id is not None, result.failures
    row = store.artifact_by_id(result.artifact_id)
    assert row is not None and row["verification"] == "gate-v15"
    npl, allowance, estimate = json.loads(row["citations_json"])
    assert (npl["cite"], allowance["cite"]) == ("[f:1]", "[f:2]") and "lane" not in npl
    assert estimate == {
        "cite": "[f:1] [f:2]",
        "lane": "analyst_estimate",
        "kind": "scenario",
        "figure": "9.0%",
        "sentence": SOURCED,
    }


def test_the_model_evaluation_admits_what_save_admits(store: KernelStore) -> None:
    """Round 4, finding 1: a writer that follows the skill must not lose the contest for it."""
    result = "Scenario: NPL was 9.0% [e:scenario] in Q3 2026, not 7.3% [f:1]."
    for judged, fiscal_end in ((ENDS[-1], "1231"), ("2026-12-31", "1231"), (ENDS[-1], "0630")):
        store.begin()
        store.set_fiscal_year_end(1, fiscal_end)
        store.commit()
        case = {"ticker": "ACME", "period_end": "2026-12-31", "verdict_period": judged}
        for body in (SOURCED, f"## Forward scenarios\n{SOURCED}", STRESS, result,
                     "Estimate: Q4 2026 NPL would be 9.0% [e:estimate] against 7.3% [f:1]."):  # fmt: skip
            saved = artifacts.save(
                store, kind="research_memo", ticker="ACME", period_end="2026-12-31", body_md=body,
                input_sha256=f"{judged}{fiscal_end}{body}", verdict_period=judged,
            )  # fmt: skip
            assert modeleval.gate(store, case, body) == saved.failures, body
            assert saved.saved or body != SOURCED
    undated = {"ticker": "ACME", "period_end": ENDS[-1]}  # as ``save`` with no verdict quarter
    assert modeleval.gate(store, undated, SOURCED) == []
    for refusing in ({"ticker": "NOPE"}, {"purpose": "ask"}):  # Ask itself takes no estimate
        failures = modeleval.gate(store, undated | refusing, SOURCED)
        assert [f.reason for f in failures] == ["estimate_not_recorded"], refusing
    answer = ask.ask(store, "ACME", "What if NPL rose?", lambda _: SOURCED, period_end=ENDS[-1])
    assert [f["reason"] for f in answer.failures] == ["estimate_not_recorded"]


def test_a_valuation_drivers_section_survives_assembly(store: KernelStore) -> None:
    """Round 4, finding 2: only the code-written ``## Valuation`` section is replaced."""
    drafted = f"## Valuation drivers\n\n{SOURCED}"
    priced = f"{valuation.HEADING}\nNot calculated: no price."
    for text in (
        f"## Read\nText.\n\n{drafted}\n\n## Watch\nChurn.",
        f"## Read\nText.\n\n{drafted}\n\n{valuation.HEADING}\nAn old line.\n\n## Watch\nChurn.",
        f"## Read\nText.\n\n{valuation.HEADING}  \nAn old line.\n\n{drafted}\n\n## Watch\nChurn.",
    ):
        body = loop.assembled(store, "ACME", ENDS[-1], text, priced, as_of=DAY)
        assert drafted in body and "## Watch\nChurn." in body
        assert body.count(priced) == 1 and "An old line" not in body
        assert loop.assembled(store, "ACME", ENDS[-1], body, priced, as_of=DAY).count(drafted) == 1
        assert _refused(store, body) == []
        assert [e["figure"] for e in _estimates(store, body)] == ["9.0%"]
        saved = artifacts.save(store, kind="research_memo", ticker="ACME", period_end=ENDS[-1],
                               body_md=body, input_sha256=body)  # fmt: skip
        assert saved.saved
        shown = reader._stored_valuation(store, 1)  # pyright: ignore[reportPrivateUsage]
        assert "no price" in shown and "9.0%" not in shown


def test_a_refused_estimate_comes_back_with_the_way_to_fix_it(store: KernelStore) -> None:
    def retry(body: str, reported: artifacts.Reported | None = REPORTED) -> str:
        failures, _ = artifacts.check(store, body, require_case=False, reported=reported)
        assert failures
        return loop.revision(body, failures, "ORIGINAL")

    asked = retry("Estimate: revenue was $99B [e:estimate]; NPL was 7.3% [f:1].")
    assert "write would or could, not was" in asked and "cite the baseline" in asked
    assert "write would or could" not in retry("The NPL ratio was 8.3% [f:1].")
    unrecorded = retry(SOURCED, None)
    assert "leave each [e:] figure out" in unrecorded and "cite the baseline" not in unrecorded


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
