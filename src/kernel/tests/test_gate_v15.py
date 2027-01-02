"""gate-v15: actuals, guidance and estimates are admitted apart. A DCF run supports its own
assumptions, a figure marked ``[e:<kind>@<period>]`` is admitted and recorded when the period it
declares is still to come, and every figure without that token needs its source. Synthetic issuers;
no network, no LLM."""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import (
    artifacts,
    ask,
    dcf,
    drivers,
    loop,
    modeleval,
    portfolio,
    reader,
    research,
    valuation,
)
from kernel.store import KernelStore
from kernel.tests import dcf_synthetic as synthetic

ENDS = ["2026-03-31", "2026-06-30", "2026-09-30"]
DAY = dt.date(2026, 11, 20)
MISCITED, UNCITED = "figure_not_in_cited_source", "uncited_figure"
OUTSIDE, UNANCHORED = "estimate_outside_forward_lane", "estimate_without_baseline"
UNDATED, INVALID = "estimate_period_missing", "estimate_period_invalid"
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
    assert artifacts.GATE_VERSION == "gate-v23"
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
    for kept in ("Year 5% growth", "Year 5.2 million", "last year $5 million left"):
        assert len(list(artifacts.figures(kept))) == 1, kept
    for ignored in ("last year 5 customers left", "Year-11"):
        assert list(artifacts.figures(ignored)) == [], ignored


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
    "Scenario: the 90-day NPL ratio was 7.3% [f:1]; if it rose to 9.0% [e:scenario@FY2028], losses "
    "would exceed the allowance of $2.1 billion."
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
        stressed = "NPL could go from 7.3% [f:1] to 9.0% [e:scenario@FY2028]"
        for body in (
            f"Scenario: {stressed} and {actual}.",
            f"## Forward scenarios\n{stressed}; {actual}.",
        ):
            assert _refused(store, body) == [(figure, MISCITED)], body


@pytest.mark.parametrize(
    ("body", "figures"),
    [
        (SOURCED, ["9.0%"]),
        ("- **Scenario:** NPL rises to **9.0%** [e:scenario@Y1] from 7.3% [f:1], and losses follow.",
         ["9.0%"]),
        ("**Estimate**: FY28 NPL of 9.0%[e:estimate@FY2028] against 7.3% today [f:1].", ["9.0%"]),
        ("Estimate: 50 million [e:estimate@FY2028] customers; growth of 21% [p:1].",
         ["50 million"]),
        ("Scenario: NPL would be 9.0%-10.5% [e:scenario@FY2028] against 7.3% [f:1].",
         ["9.0%", "10.5%"]),
        ("Scenario: losses would be $3-4 billion [e:scenario@Q4-2026] against $2.1 billion [f:2].",
         ["$3", "4 billion"]),
        ("## Forecast\n### Credit\nWe expect NPL of 9.0% [e:estimate@FY2028] against 7.3% [f:1].",
         ["9.0%"]),
        ("## Forecast & valuation drivers\nNPL of 9.0% [e:estimate@FY2028] against 7.3% [f:1].",
         ["9.0%"]),
        # Under a forward heading the baseline may be in the sentence before, on the same line.
        ("## Valuation drivers\nNPL was 7.3% [f:1]. It could reach 9.0% [e:estimate@FY2028].",
         ["9.0%"]),
        ("## Forward scenarios\n| Metric | Now | Bear | Base | Bull |\n| --- | --- | --- | --- | --- |\n"
         "| NPL ratio | 7.3% [f:1] | 10% [e:scenario@FY2028] | 9% [e:scenario@FY2028] "
         "| 8% [e:scenario@FY2028] |", ["10%", "9%", "8%"]),
        # Ordinary forward wording, whatever its verb or tense.
        ("Estimate: We estimate NPL of 9.0% [e:estimate@FY2027] against 7.3% [f:1].", ["9.0%"]),
        ("## Forward scenarios\nIn a stress, NPL reaches 9.0% [e:scenario@FY2027] from 7.3% [f:1].",
         ["9.0%"]),
        ("## Forecast\nFrom 21% [p:1], growth fades to 4.5% [e:estimate@terminal].", ["4.5%"]),
        ("## Forecast\nThe margin hits 22% [e:estimate@Y10]; growth is guided to 21% [p:1].",
         ["22%"]),
        ("Scenario: a repeat of the 2020 recession took NPL to 9.0% [e:scenario@FY2028] from 7.3% in "
         "Q3 2026 [f:1].", ["9.0%"]),
    ],
)  # fmt: skip
def test_a_marked_and_anchored_estimate_is_admitted_and_recorded(
    store: KernelStore, body: str, figures: list[str]
) -> None:
    assert _refused(store, body) == []
    found = _estimates(store, body)
    assert [e["figure"] for e in found] == figures
    assert all(e["cite"] for e in found)
    assert all(f"[e:{e['kind']}@{e['period']}]" in str(e["sentence"]) for e in found)
    # A caller that keeps no record of what it admits takes none.
    assert _refused(store, body, None) == [(f, "estimate_not_recorded") for f in figures]


@pytest.mark.parametrize(
    ("body", "failures"),
    [
        ("Scenario: the NPL ratio could reach 9.0% [e:scenario@FY2028].", [("9.0%", UNANCHORED)]),
        ("## Forward scenarios\nNPL could reach 9.0% [e:scenario@FY2028].\nIt was 7.3% [f:1].",
         [("9.0%", UNANCHORED)]),
        ("The NPL ratio was 7.3% [f:1] and could reach 9.0% [e:scenario@FY2028].",
         [("9.0%", OUTSIDE)]),
        ("Scenario: it was 7.3% [f:1]. NPL could reach 9.0% [e:scenario@FY2028].",
         [("9.0%", OUTSIDE)]),
        ("## Forward scenarios\nNone.\n## Watch\nNPL of 9.0% [e:scenario@FY2028], not 7.3% [f:1].",
         [("9.0%", OUTSIDE)]),
        ("## Forecast accuracy\nNPL of 9.0% [e:estimate@FY2028], not 7.3% [f:1].",
         [("9.0%", OUTSIDE)]),
        ("Scenario: NPL of 9.0% [e:guess@FY2028] against 7.3% [f:1].",
         [("[e:guess@FY2028]", "unknown_citation"), ("9.0%", MISCITED)]),
        ("Scenario: NPL of 9.0% [e:FY2028] against 7.3% [f:1].",
         [("[e:FY2028]", "unknown_citation"), ("9.0%", MISCITED)]),
        # The token marks the figure straight before it and no other.
        ("Scenario: NPL of 9.0% of loans [e:scenario@FY2028] against 7.3% [f:1].",
         [("[e:scenario@FY2028]", STRAY), ("9.0%", MISCITED)]),
        ("Scenario: NPL was 7.3% [f:1] [e:scenario@Q4-2026].", [("[e:scenario@Q4-2026]", STRAY)]),
        ("Scenario: NPL would be 9.0% or 10.5% [e:scenario@FY2028] against 7.3% [f:1].",
         [("9.0%", MISCITED)]),
        # "8.3% to 9.0%" may start from an actual, so its first figure is not taken as marked.
        ("Scenario: NPL could go from 8.3% to 9.0% [e:scenario@FY2028], not 7.3% [f:1].",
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
        body = f"Estimate: the NPL ratio could reach 9.0% [e:estimate@FY2028] {cite}."
        assert _refused(store, body) == [(cite, reason), ("9.0%", UNANCHORED)]


@pytest.mark.parametrize(
    ("reason", "refs"),
    [
        (None, ("FY2026", "2026", "H2-2026", "Q4-2026", "Q1-2027", "H1-2027", "FY2028", "2028",
                "Y1", "Y9", "Y10", "terminal", "fy2028", "q4-2026", "y10", "Terminal")),
        (ENDED, ("Q3-2026", "Q1-2026", "H1-2026", "FY2025", "2025", "H2-2025", "q3-2026")),
        (INVALID, ("TTM", "LTM", "last-year", "FY20", "FY28", "Q4-26", "Q5-2027", "H3-2027", "Q4",
                   "Y0", "Y11", "Y100", "Q4 2026", " FY2028", "2027-12-31", "FY2028@FY2029")),
        (UNDATED, ("",)),
    ],
)  # fmt: skip
def test_the_declared_period_decides(
    store: KernelStore, reason: str | None, refs: tuple[str, ...]
) -> None:
    for ref in refs:
        for body in (
            f"Estimate: NPL would be 9.0% [e:estimate@{ref}] against 7.3% [f:1].",
            f"## Forward scenarios\n| NPL ratio | 7.3% [f:1] | 9.0% [e:scenario@{ref}] |",
        ):
            assert _refused(store, body) == ([("9.0%", reason)] if reason else []), body
            assert [e["period"] for e in _estimates(store, body)] == ([] if reason else [ref])


def test_the_prose_never_stands_in_for_the_declared_period(store: KernelStore) -> None:
    for claim, reason in (
        ("NPL would be 9.0% [e:estimate] in FY2028", UNDATED),
        ("our FY2028 scenario has NPL at 9.0% [e:scenario]", UNDATED),
        ("NPL would be 9.0% [e:estimate@Q3-2026] in FY2028", ENDED),
        ("after Q3 2026, NPL peaked and then rose to 9.0% [e:estimate@FY2028]", None),
    ):
        body = f"Estimate: {claim}; it was 7.3% last quarter [f:1]."
        assert _refused(store, body) == ([("9.0%", reason)] if reason else []), body


def test_a_declared_period_is_read_in_the_fiscal_calendar(store: KernelStore) -> None:
    """The artifact's quarter decides, not the day of the check. For a January year end, the
    October 2026 quarter is the third of fiscal 2027."""
    january = artifacts.Reported("2026-11-01", 1)  # a 52/53-week close in the first days
    june = artifacts.Reported("2026-09-30", 6)
    for reported, ended, ahead in (
        (artifacts.Reported("2026-06-30"), ("Q2-2026", "H1-2026"), ("Q3-2026", "H2-2026")),
        (artifacts.Reported("2026-12-31"), ("Q4-2026", "H2-2026", "FY2026"), ("Q1-2027",)),
        (january, ("Q3-2027", "H1-2027", "FY2026", "2026"), ("Q4-2027", "H2-2027", "FY2027")),
        (june, ("Q1-2027", "FY2026", "2026"), ("Q2-2027", "H1-2027", "2027")),
    ):
        for period in (*ended, *ahead):
            body = f"Estimate: growth of 40% [e:estimate@{period}]; NPL was 7.3% [f:1]."
            refused = [("40%", ENDED)] if period in ended else []
            assert _refused(store, body, reported) == refused, (reported, period)


def test_save_reads_estimates_against_the_quarter_it_judges(store: KernelStore) -> None:
    body = "Estimate: NPL would be 9.0% [e:estimate@Q4-2026] against 7.3% [f:1]."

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
    assert row is not None and row["verification"] == artifacts.GATE_VERSION
    npl, allowance, estimate = json.loads(row["citations_json"])
    assert (npl["cite"], allowance["cite"]) == ("[f:1]", "[f:2]") and "lane" not in npl
    assert estimate == {
        "cite": "[f:1] [f:2]",
        "lane": "analyst_estimate",
        "kind": "scenario",
        "period": "FY2028",
        "figure": "9.0%",
        "sentence": SOURCED,
    }


def test_the_model_evaluation_admits_what_save_admits(store: KernelStore) -> None:
    """Round 4, finding 1: a writer that follows the skill must not lose the contest for it."""
    result = "Scenario: NPL was 9.0% [e:scenario@Q3-2026], not 7.3% [f:1]."
    for judged, fiscal_end in ((ENDS[-1], "1231"), ("2026-12-31", "1231"), (ENDS[-1], "0630")):
        store.begin()
        store.set_fiscal_year_end(1, fiscal_end)
        store.commit()
        case = {"ticker": "ACME", "period_end": "2026-12-31", "verdict_period": judged}
        for body in (SOURCED, f"## Forward scenarios\n{SOURCED}", STRESS, result,
                     "Estimate: NPL would be 9.0% [e:estimate] against 7.3% [f:1].",
                     "Estimate: NPL would be 9.0% [e:estimate@Q4-2026] against 7.3% [f:1]."):  # fmt: skip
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

    fixes = {
        UNDATED: "declare the period in the token",
        INVALID: "write the period as FY2028",
        ENDED: "estimate a later period",
        UNANCHORED: "cite the reported figure the estimate starts from",
        OUTSIDE: "open its sentence with Estimate: or Scenario:",
    }
    for reason, body in (
        (UNDATED, "Estimate: NPL of 9.0% [e:estimate] against 7.3% [f:1]."),
        (INVALID, "Estimate: NPL of 9.0% [e:estimate@TTM] against 7.3% [f:1]."),
        (ENDED, "Estimate: NPL of 9.0% [e:estimate@FY2025] against 7.3% [f:1]."),
        (UNANCHORED, "Estimate: NPL of 9.0% [e:estimate@FY2028]."),
        (OUTSIDE, "NPL of 9.0% [e:estimate@FY2028] against 7.3% [f:1]."),
    ):
        asked = retry(body)
        assert [name for name, fix in fixes.items() if fix in asked] == [reason]
        assert "straight after the figure" in asked
    for other in (retry("The NPL ratio was 8.3% [f:1]."), unrecorded := retry(SOURCED, None)):
        assert not any(fix in other for fix in fixes.values())
    assert "leave each [e:] figure out" in unrecorded


def _undated(text: str) -> list[str]:
    """The tokens a text shows with no period, but for its one sentence that says they are refused."""
    refusal = f"The gate refuses a bare `[e:estimate]` or `[e:scenario]` (`{UNDATED}`)"
    assert text.count(refusal) == 1
    return re.findall(r"\[e:[^@\]]*\]", text.replace(refusal, ""))


@pytest.mark.parametrize("name", ["research", "readout"])
def test_each_skill_teaches_only_tokens_the_gate_admits(store: KernelStore, name: str) -> None:
    text = loop.skill(name)
    taught = set(re.findall(r"\[e:\w+@\w[\w-]*\]", text))
    assert {"[e:estimate@FY2028]", "[e:scenario@Q4-2026]", "[e:scenario@Y10]",
            "[e:estimate@terminal]"} <= taught  # fmt: skip
    for token in taught:
        assert _refused(store, f"Estimate: NPL of 9.0% {token} against 7.3% [f:1].") == [], token
    assert _undated(text) == []
    assert all(reason in text for reason in (UNDATED, INVALID, ENDED, UNANCHORED))


@pytest.mark.parametrize("writer", [loop, research])
def test_each_writer_prompt_teaches_no_token_without_a_period(writer: Any) -> None:
    assert _undated(writer.prompt({})) == []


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


# --- a text about one issuer cites no fact of another --------------------------------------------


def _peer_revenue(store: KernelStore) -> str:
    """BETA's revenue of $9.0 billion: its cite."""
    store.begin()
    store.insert_rows("issuers", [{"id": 2, "ticker": "BETA"}])
    row = {"issuer_id": 2, "metric_key": "fin:revenue", "value": 9e9, "period_end": ENDS[-1]}
    row |= {"period_type": "Q3", "unit": "USD", "currency": "USD", "dims_json": "{}"}
    fact_id = store.insert_one("facts", row | {"kind": "reported", "status": "admitted"})
    store.commit()
    return f"[f:{fact_id}]"


def test_no_path_about_one_issuer_takes_a_fact_of_another(store: KernelStore) -> None:
    body = f"BETA's revenue was $9.0 billion {_peer_revenue(store)}."
    prompts: list[str] = []

    def writer(prompt: str) -> str:
        prompts.append(prompt)
        return body

    answer = ask.ask(store, "ACME", "How does BETA compare?", writer, period_end=ENDS[-1])
    assert answer.status == "refused" and len(prompts) == 2
    assert [f["reason"].partition(":")[0] for f in answer.failures] == [artifacts.ISSUER_MISMATCH]
    assert "cite this issuer's own fact" in prompts[1]
    price = _series("weight:BETA", "weight", 0.1, "ratio") | {"ticker": "BETA"}
    store.add_series([price])
    for purpose in ("readout", "ask"):
        case = {"ticker": "ACME", "period_end": ENDS[-1], "purpose": purpose}
        (failure,) = modeleval.gate(store, case, body)
        assert failure.reason.startswith(artifacts.ISSUER_MISMATCH)
        assert modeleval.gate(store, case | {"ticker": "BETA"}, body) == []


def test_a_portfolio_question_cites_any_issuer(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.begin()
    store.insert_rows("issuers", [{"id": 3, "ticker": ask.PORTFOLIO}])
    store.commit()
    evidence: tuple[dict[str, Any], dict[str, str], set[str]] = ({"as_of": ENDS[-1]}, {}, set())

    def held(
        _store: KernelStore, *, on: dt.date
    ) -> tuple[dict[str, Any], dict[str, str], set[str]]:
        return evidence

    monkeypatch.setattr(portfolio, "evidence", held)
    body = (
        f"BETA's revenue was $9.0 billion {_peer_revenue(store)} and "
        "ACME's 90-day NPL ratio was 7.3% [f:1]."
    )
    answer = ask.ask(store, ask.PORTFOLIO, "Compare them", lambda _: body, today=DAY)
    assert (answer.status, answer.failures) == ("answered", [])
