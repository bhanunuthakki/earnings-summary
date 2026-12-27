"""What the review of two live workbooks found: units, splits, open points, guidance and limits."""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

from kernel import (
    commitments,
    dcf_check,
    dcf_drivers,
    dcf_history,
    dcf_readiness,
    dcf_workbook,
    thesis,
    valuation,
)
from kernel.dcf_draft import CASE_COL
from kernel.dcf_reading import Line, Reading
from kernel.store import KernelStore
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests import dcf_synthetic as synthetic

ENGINE, DAY = "driver:acv", "2026-11-21"
DOLLARS = {k: v for k, v in synthetic.ACV.items() if k not in ("adr_ratio", "fx_to_usd")}
RUNS = {"evidence": ("NOW", DOLLARS), "core": ("VEEV", synthetic.ACV_CORE)}
OPEN, WHOLE = "Do not trust yet", "Tests of the whole model"
YEAR_END = dt.date(2026, 12, 31)


def _gives(answer: Any) -> Callable[..., Any]:
    def stand_in(*_: Any) -> Any:
        return answer

    return stand_in


def _store(path: Path, name: str = "evidence") -> KernelStore:
    store = kit.store_for(path, RUNS[name][0])
    if name == "evidence":
        kit.evidence(store, "NOW")
    return store


def _read(store: KernelStore, name: str = "evidence") -> Reading:
    ticker, inputs = RUNS[name]
    row = kit.saved(store, ticker, ENGINE, inputs)
    return Reading(dcf_workbook.build(row, store, DAY).content)


def _row(read: Reading, tab: str, heading: str, label: str) -> Line:
    (found,) = [x for x in read.under(tab, heading) if x.label == label]
    return found


def _said(read: Reading, label: str) -> Any:
    return read.figure(_row(read, "Valuation", OPEN, label), 2)


def _history_row(read: Reading, label: str) -> Line:
    (found,) = [x for x in read.lines if x.tab == "Historicals" and x.label == label]
    return found


def _add_facts(
    store: KernelStore, ticker: str, key: str, unit: str, held: Sequence[tuple[str, str, float]]
) -> None:
    issuer = store.issuer_id(ticker)
    if not store.documents_by_id([901]):
        store.insert_rows(
            "documents",
            [{"id": 901, "issuer_id": issuer, "kind": "sec_annual_report", "source": "sec_edgar"}],
        )
    family = "financial" if key.startswith("fin:") else "kpi"
    store.ensure_metrics([{"key": key, "family": family, "label": key.rpartition(":")[2]}])
    store.insert_rows(
        "facts",
        [
            {
                "issuer_id": issuer,
                "document_id": 901,
                "status": "admitted",
                "metric_key": key,
                "period_end": end,
                "period_type": kind,
                "dims_json": "{}",
                "value": value,
                "unit": unit,
                "raw_value_text": str(value),
                "kind": "reported",
                "extractor": "kernel.extract.test",
            }
            for end, kind, value in held
        ],
    )
    store.commit()


def _claim(
    store: KernelStore,
    metric: str,
    low: float,
    quote: str,
    *,
    unit: str = "USD",
    high: float | None = None,
    made: str = "2026-10-28",
) -> None:
    store.ensure_metrics([{"key": f"claim:{metric}", "family": "kpi", "label": "guidance"}])
    bounds = {"comparator": "range", "low": low, "high": high, "formula": None, "span": "year"}
    store.insert_rows(
        "facts",
        [
            {
                "issuer_id": store.issuer_id("NOW"),
                "document_id": 900,
                "status": "admitted",
                "metric_key": f"claim:{metric}",
                "period_end": YEAR_END.isoformat(),
                "dims_json": json.dumps({"made": made, "span": "year"}),
                "value": low,
                "text_value": json.dumps(bounds, sort_keys=True),
                "unit": unit,
                "excerpt": quote,
                "speaker": "CFO",
                "kind": "management_claim",
            }
        ],
    )
    store.commit()


# --- the reported history ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "unit", "shown", "fmt", "words"),
    [
        (1_179_771_000.0, "usd", 1179.771, "n", ""),
        (1_179_771_000.0, "USD", 1179.771, "n", ""),
        (2_500_000_000.0, "EUR", 2500.0, "n", ""),
        (1_179.771, "usd_m", 1179.771, "n", ""),
        (1_179.771, "millions", 1179.771, "n", ""),
        (1_179_771.0, "thousands", 1179.771, "n", ""),
        (1.5, "usd_b", 1500.0, "n", ""),
        (12.5, "percent", 0.125, "p", ""),
        (12.5, "pct", 0.125, "p", ""),
        (0.125, "ratio", 0.125, "p", ""),
        (150.0, "bps", 0.015, "p", ""),
        (115.0, "count", 115.0, "n", "A count, not in millions"),
        (43.21, "USD", 43.21, "d2", "In single units of the currency, not in millions"),
        (7.0, "turns", 7.0, "n", "As stored, not scaled"),
        (7.0, None, 7.0, "n", "As stored, not scaled"),
    ],
)
def test_a_stored_measure_is_put_in_the_units_of_the_tab(
    value: float, unit: str | None, shown: float, fmt: str, words: str
) -> None:
    got = dcf_history.in_units(value, unit)
    assert got == (pytest.approx(shown), fmt, words)


def test_a_measure_in_whole_dollars_is_shown_in_millions(tmp_path: Path) -> None:
    store = _store(tmp_path, "core")
    for name, unit, value in (
        ("rd_quality_subscription_revenue", "usd", 1_179_771_000.0),
        ("vault_crm_live_customer_count_top_20_commitments", "count", 115.0),
    ):
        _add_facts(store, "VEEV", f"kpi:VEEV:{name}", unit, [("2025-12-31", "FY", value)])
    read = _read(store, "core")
    row = _history_row(read, "R&D and quality subscription revenue")
    assert read.figure(row, dcf_history.LAST_YEAR) == pytest.approx(1179.771)
    assert "not" not in read.note(row)
    row = _history_row(read, "Customers live on Vault CRM")
    assert read.figure(row, dcf_history.LAST_YEAR) == 115.0
    assert read.note(row).startswith("A count, not in millions. [f:")


COUNTS = [("2023-12-31", "FY", 205e6), ("2024-12-31", "FY", 1_040e6), ("2025-12-31", "FY", 1_047e6)]
EPS = [("2023-12-31", "FY", 8.42), ("2024-12-31", "FY", 1.37), ("2025-12-31", "FY", 1.67)]
SHARE_ROWS = ("Diluted shares, average (millions)", "GAAP earnings per share, diluted")


@pytest.mark.parametrize(
    ("split", "words"),
    [
        (("2025-12-18", 5.0), "before the 5-for-1 split of 2025-12-18"),
        (("2025-12-18", 2.0), "on another share basis: a split or a large share issue came after"),
        (("2022-06-01", 5.0), "on another share basis: a split or a large share issue came after"),
        (None, "on another share basis: a split or a large share issue came after"),
    ],
    ids=["split", "other-size", "earlier", "none"],
)
def test_years_from_before_a_split_are_named_on_both_share_rows(
    tmp_path: Path, split: tuple[str, float] | None, words: str
) -> None:
    store = _store(tmp_path)
    _add_facts(store, "NOW", "fin:weighted_avg_shares_diluted", "shares", COUNTS)
    _add_facts(store, "NOW", "fin:eps_diluted", "USD/shares", EPS)
    if split is not None:
        row = {
            "series_key": "price:NOW",
            "ticker": "NOW",
            "kind": "price",
            "observed_on": split[0],
            "value": 30.0,
            "unit": "USD",
            "currency": "USD",
            "publisher": "test",
            "detail_json": json.dumps({"split": split[1]}),
            "captured_at": f"{split[0]}T00:00:00+00:00",
            "supersedes_id": None,
        }
        store.add_series([row])
        store.commit()
    read = _read(store)
    for label in SHARE_ROWS:
        note = read.note(_history_row(read, label))
        assert note.startswith(f"FY2023A is as filed, {words}. [f:"), note


YEARS_BEFORE = [(f"{year}-12-31", "FY", 40e6) for year in range(2021, 2026)]
EARLIER = [("2025-03-31", "Q1"), ("2025-06-30", "Q2"), ("2025-09-30", "Q3")]


@pytest.mark.parametrize(
    ("quarter", "named"),
    [
        (1_000e6, "FY2021A to FY2025A are as filed, "),
        (40e6, "FY2021A to FY2025A and Q1 FY2025A to Q3 FY2025A are as filed, "),
    ],
    ids=["restated", "as-filed"],
)
def test_last_years_quarters_are_named_only_when_they_are_on_the_old_basis(
    tmp_path: Path, quarter: float, named: str
) -> None:
    store = _store(tmp_path)
    counts = [*YEARS_BEFORE, *((end, kind, quarter) for end, kind in EARLIER)]
    counts.append(("2026-03-31", "Q1", 990e6))
    _add_facts(store, "NOW", "fin:weighted_avg_shares_diluted", "shares", counts)
    note = _read(store).note(_history_row(_read(store), SHARE_ROWS[0]))
    assert note.startswith(named), note
    assert note.count("as filed") == 1


def test_a_steady_share_count_has_no_split_note(tmp_path: Path) -> None:
    store = _store(tmp_path)
    steady = [(end, kind, 1_040e6 * 1.7**n) for n, (end, kind, _) in enumerate(COUNTS)]
    _add_facts(store, "NOW", "fin:weighted_avg_shares_diluted", "shares", steady)
    read = _read(store)
    assert "as filed" not in read.note(_history_row(read, SHARE_ROWS[0]))


def test_reported_rows_do_not_call_two_add_backs_non_gaap(tmp_path: Path) -> None:
    read = _read(_store(tmp_path))
    for tab in ("Historicals", "Model"):
        labels = [x.label for x in read.lines if x.tab == tab]
        assert "Operating income (ex-SBC & amort.)" in labels
        assert "Operating margin (ex-SBC & amort.)" in labels
        (row,) = [x for x in read.lines if x.tab == tab and x.label == dcf_history.EX_COSTS]
        assert "excludes other one-off items" in read.note(row)
    assert not [x for x in read.lines if x.tab == "Historicals" and "non-gaap" in x.label.lower()]
    row = _history_row(read, dcf_history.EX_COSTS_MARGIN)
    assert read.figure(row, dcf_history.LAST_YEAR) == pytest.approx((90 + 130 + 20) / 950)


# --- open points ---------------------------------------------------------------------------------


def test_the_open_points_list_each_status_that_is_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crossed = {"bear": (3, 0.12)}
    limits = [
        dcf_readiness.Limit("r1", "Margin", "Operating margin below 15%", crossed, tested=True),
        dcf_readiness.Limit("r2", "Growth", "Revenue growth below 2%", {}, tested=True),
    ]
    monkeypatch.setattr(dcf_readiness, "thesis_limits", _gives(limits))
    monkeypatch.setattr(dcf_readiness, "do_not_trust", _gives([]))
    read = _read(_store(tmp_path))
    assert _said(read, "Open points") == "The rows below list what is open."
    assert _said(read, "Consensus gaps over the limit").startswith("Revenue, FY2026E. ")
    assert _said(read, "Outside company guidance") == "Revenue. "
    assert _said(read, "Evidence too old or missing") == "None."
    assert _said(read, "Thesis limits crossed") == "Operating margin below 15%. "
    tests = _said(read, "Tests that say REVIEW")
    for label, words in (
        ("Implied growth test: bear, base, bull", "Implied growth"),
        ("Fade range test: bear, base, bull", "Fade range"),
    ):
        row = _row(read, "Valuation", OPEN, label)
        for case, col in zip(CASE_COL, (2, 3, 4), strict=True):
            state = read.figure(row, col)
            assert (f"{words}, {case}. " in tests) is (state == "REVIEW")


def test_missing_evidence_is_an_open_point(tmp_path: Path) -> None:
    said = _said(_read(_store(tmp_path, "core"), "core"), "Evidence too old or missing")
    assert "Consensus, later years: MISSING. " in said and "Peer multiples: MISSING. " in said


def test_nothing_open_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dcf_readiness, "do_not_trust", _gives([]))
    kinds = ("tests", "gaps", "guided", "fresh", "limits")
    monkeypatch.setattr(dcf_workbook, "_signs", _gives({k: [] for k in kinds}))
    assert _said(_read(_store(tmp_path)), "Open points") == "None is known."


def test_the_longest_open_list_fits_its_row() -> None:
    room = sum(12.5 * 7 + 5 for _ in range(9)) + 985
    words = "".join(f"{x}, FY{y}E. " for x in ("Revenue", "EPS") for y in range(2026, 2034))
    assert dcf_check.text_width(words, 10.0, bold=False) < room


def test_an_input_without_a_cell_is_named_with_its_value(tmp_path: Path) -> None:
    read = _read(_store(tmp_path, "core"), "core")
    count = _row(read, "Valuation", WHOLE, "Inputs of the run that no cell shows")
    assert read.figure(count, 2) == 1
    row = _row(read, "Valuation", WHOLE, "Not in a cell, overlay: Overlay product")
    assert read.figure(row, 2) == "0"


# --- the largest judgment ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("effect", "how", "one_way", "words"),
    [
        (
            -28.5,
            "Base path held at its year 1 level",
            True,
            "Downside test: base path held at its year 1 level lowers the value by $",
        ),
        (
            27.5,
            "Base path held at its year 1 level",
            True,
            "Upside test: base path held at its year 1 level raises the value by $",
        ),
        (
            -14.3,
            "Base set to its bear or bull level",
            False,
            "Downside test: base set to its bear or bull level, the wider of its two moves, "
            "lowers the value by $",
        ),
    ],
    ids=["down", "up", "wider"],
)
def test_the_largest_judgment_says_which_way_it_moves_the_value(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    effect: float,
    how: str,
    one_way: bool,
    words: str,
) -> None:
    only = [dcf_readiness.Judgment("operating_expenses", "Cost leverage", effect, how, one_way)]
    monkeypatch.setattr(dcf_readiness, "judgments", _gives(only))
    read = _read(_store(tmp_path))
    (row,) = [x for x in read.lines if x.tab == "How to Use" and x.label == "Rests most on"]
    said = read.figure(row, 2)
    assert said == f"Cost leverage. {words}{abs(effect):.2f} a share"


def test_a_held_path_is_one_way_and_a_level_is_not() -> None:
    ranked = dcf_readiness.judgments(ENGINE, synthetic.ACV_CORE)
    held = {x.key: x for x in ranked}
    assert not held["operating_expenses"].one_way and not held["exit_multiple"].one_way
    assert held["operating_expenses"].how == "Base set to its bear or bull path"
    assert held["exit_multiple"].how == "Base set to its bear or bull level"


def test_hypergrowth_segment_judgment_uses_bear_and_bull_not_year_one_flat() -> None:
    from kernel.tests.test_dcf_archetypes import SETS

    inputs = {
        **SETS["GOOGL"],
        "base:seg_c_volume:y1": 0.925,
        "base:seg_c_volume:y2": 0.55,
        "base:seg_c_volume:y5": 0.22,
        "base:seg_c_volume:y10": 0.12,
    }
    ranked = dcf_readiness.judgments("driver:capacity_capex", inputs)
    top = ranked[0]
    base_val = dcf_drivers.value("driver:capacity_capex", inputs)
    assert abs(top.effect) < base_val * 3


def test_segment_and_lever_thesis_limits_match_spec_lines() -> None:
    amzn_spec = dcf_drivers.load_spec("AMZN")
    googl_spec = dcf_drivers.load_spec("GOOGL")
    meta_spec = dcf_drivers.load_spec("META")
    rbrk_spec = dcf_drivers.load_spec("RBRK")
    meli_spec = dcf_drivers.load_spec("MELI")
    assert dcf_readiness.line_of("AWS YoY Growth", amzn_spec)[0] == "seg:seg_a:revenue_growth"
    assert (
        dcf_readiness.line_of("Advertising Revenue Growth", amzn_spec)[0]
        == "seg:seg_c:revenue_growth"
    )
    assert dcf_readiness.line_of("AWS Operating Margin", amzn_spec)[0] is None
    assert (
        dcf_readiness.line_of("GCP Revenue YoY Growth", googl_spec)[0] == "seg:seg_c:revenue_growth"
    )
    assert (
        dcf_readiness.line_of("Google Search Revenue Growth", googl_spec)[0]
        == "seg:seg_a:revenue_growth"
    )
    assert dcf_readiness.line_of("DAP YoY Growth", meta_spec)[0] == "seg:seg_a:volume_growth"
    assert dcf_readiness.line_of("FoA Revenue Growth", meta_spec)[0] == "seg:seg_a:revenue_growth"
    assert dcf_readiness.line_of("Subscription ARR YoY Growth", rbrk_spec)[0] == "acv_growth"
    assert dcf_readiness.line_of("GMV YoY Growth", meli_spec)[0] == "gross_volume_growth"
    assert dcf_readiness.line_of("TPV YoY Growth", meli_spec)[0] == "payment_volume_growth"


def test_low_capital_return_case_flags_terminal_checks_as_review() -> None:
    from kernel.tests.test_dcf_archetypes import SETS

    inputs = {
        **SETS["AMZN"],
        "ronic": 0.35,
        "bear:capex:y1": 0.25,
        "bear:capex:y2": 0.25,
        "bear:capex:y5": 0.22,
        "bear:capex:y10": 0.18,
    }
    out = dcf_drivers.ENGINES["driver:capacity_capex"](inputs)
    assert out["new_capital_check"]["bear"] == "REVIEW"
    assert out["fade_check"]["bear"] == "REVIEW"
    assert out["implied_g_check"]["bear"] == "REVIEW"


# --- company guidance ----------------------------------------------------------------------------


def _guided(store: KernelStore) -> dict[str, dcf_readiness.Guided]:
    return dcf_readiness.guidance(store, "NOW", YEAR_END)


def test_subscription_guidance_is_never_read_as_total_revenue(tmp_path: Path) -> None:
    store = _store(tmp_path)
    quote = "We are raising subscription revenues to between $15,760 million and $15,785 million."
    _claim(store, "fin:revenue", 15.76e9, quote, high=15.785e9, made="2026-11-05")
    held = _guided(store)
    assert held["subscription_revenue"].high == pytest.approx(15_785.0)
    assert held["revenue"].high == pytest.approx(1_100.0)  # the guide for total revenue stays


@pytest.mark.parametrize(
    ("quote", "line"),
    [
        ("Subscription revenue of $1,000 million", "subscription_revenue"),
        ("Total revenues of $1,000 million", "revenue"),
        ("Total revenues of $1,000 million, subscription revenues of $900 million", "revenue"),
        (
            "Total revenues of $1,200 million and subscription revenues of $1,000 million",
            "subscription_revenue",
        ),
        ("We expect $1,000 million for the year", "revenue"),
    ],
)
def test_the_quote_decides_between_total_and_subscription_revenue(
    tmp_path: Path, quote: str, line: str
) -> None:
    store = kit.store_for(tmp_path, "NOW")
    store.insert_rows(
        "documents",
        [
            {
                "id": 900,
                "issuer_id": store.issuer_id("NOW"),
                "kind": "sec_annual_report",
                "source": "sec_edgar",
            }
        ],
    )
    _claim(store, "revenue", 1.0e9, quote)
    assert set(_guided(store)) == {line}


def test_an_adjusted_figure_under_a_gaap_key_goes_to_the_adjusted_line(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _claim(store, "eps_diluted", 3.9, "Non-GAAP diluted EPS of $3.90", unit="USD/shares")
    _claim(store, "operating_margin", 10.0, "GAAP operating margin of 10%", unit="percent")
    _claim(store, "calc:operating_margin", 31.5, "Operating margin of 31.5%", unit="percent")
    held = _guided(store)
    assert held["non_gaap_operating_margin"].low == pytest.approx(0.315)
    assert held["gaap_operating_margin"].low == pytest.approx(0.10)


def test_the_revenue_of_a_segment_is_never_total_revenue(tmp_path: Path) -> None:
    store = _store(tmp_path)
    quote = "We expect AI revenue to be $58 billion for the year"
    _claim(store, "segment:revenue", 58e9, quote, made="2026-11-05")
    _claim(store, "seg:revenue", 15.7e9, "to $15.7 billion, or 21% growth", made="2026-11-05")
    held = _guided(store)
    assert held["revenue"].high == pytest.approx(1_100.0)
    assert "subscription_revenue" not in held


@pytest.mark.parametrize(
    ("quote", "value", "basis"),
    [
        ("operating margin of 31.5%, and gaap diluted shares of 1.04 billion", 31.5, None),
        ("gaap eps of $1.20 and operating margin of 31.5%", 31.5, None),
        ("gaap operating margin 10 %", 10.0, "gaap"),
        ("on a non-gaap basis, operating margin for 2026 of 31.5%", 31.5, "non_gaap"),
        ("non-gaap operating margin, before 30%, is now 31.5%", 31.5, "non_gaap"),
        ("gaap eps of $1.20 and non-gaap eps of $3.90", 3.9, "non_gaap"),
        ("adjusted operating margin above last year", 31.5, "non_gaap"),
    ],
)
def test_the_basis_is_read_from_the_words_about_the_figure(
    quote: str, value: float, basis: str | None
) -> None:
    read = commitments._basis(quote, value)  # pyright: ignore[reportPrivateUsage]
    assert read == basis


def _reported_year(store: KernelStore, income: float, paid: float) -> None:
    for key, value in (("revenue", 1e9), ("operating_income", income)):
        _add_facts(store, "NOW", f"fin:{key}", "USD", [("2025-12-31", "FY", value)])
    held = [("2025-12-31", "FY", paid)]
    _add_facts(store, "NOW", "fin:stock_based_compensation", "USD", held)


@pytest.mark.parametrize(
    ("income", "paid", "line"),
    [
        (0.14e9, 0.15e9, "non_gaap_operating_margin"),
        (0.30e9, 0.15e9, "gaap_operating_margin"),
        (0.29e9, 0.01e9, "gaap_operating_margin"),
    ],
    ids=["nearer-to-adjusted", "nearer-to-gaap", "little-stock-compensation"],
)
def test_a_margin_without_a_basis_is_placed_by_the_reported_year(
    tmp_path: Path, income: float, paid: float, line: str
) -> None:
    store = _store(tmp_path)
    _reported_year(store, income, paid)
    quote = "Operating margin of 31.5%, and GAAP diluted shares of 1.04 billion"
    _claim(store, "calc:operating_margin", 31.5, quote, unit="percent")
    held = _guided(store)
    assert held[line].low == pytest.approx(0.315)
    assert len({"gaap_operating_margin", "non_gaap_operating_margin"} & set(held)) == 1


def test_a_margin_without_a_basis_follows_the_other_quarters(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _claim(store, "operating_margin", 49.0, "Performance margin 49%", unit="percent")
    quote = "We now expect non-GAAP performance margin of 52%"
    _claim(store, "operating_margin", 52.0, quote, unit="percent", made="2026-11-05")
    held = _guided(store)
    assert held["non_gaap_operating_margin"].low == pytest.approx(0.52)
    assert "gaap_operating_margin" not in held


def test_the_workbook_tests_subscription_guidance_on_its_own_line(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _claim(store, "revenue", 1.05e9, "Subscription revenues of $1,050 million", made="2026-11-05")
    read = _read(store)
    guide = "Company guidance for the first forecast year"
    total = _row(read, "Valuation", guide, "Revenue")
    assert [read.figure(total, c) for c in (3, 4)] == [1_000, 1_100]
    ours = _row(read, "Valuation", guide, "Subscription revenue")
    assert read.figure(ours, 3) == pytest.approx(1_050)
    assert read.figure(ours, 2) < read.figure(total, 2)


# --- thesis limits -------------------------------------------------------------------------------


def _rule(kpi: str, comparator: str, threshold: float) -> thesis.Rule:
    return thesis.Rule("r1", kpi, comparator, threshold, "percent", 1, f"{kpi} rule")


def _with_rule(monkeypatch: pytest.MonkeyPatch, rule: thesis.Rule) -> None:
    held = thesis.Thesis("VEEV", "0" * 64, {}, {rule.rule_id: rule})
    monkeypatch.setattr(thesis, "get", _gives(held))


def test_subscription_growth_limits_read_the_subscription_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = dcf_readiness.forecast(ENGINE, synthetic.ACV_CORE, "base")
    assert "subscription_revenue_growth" not in paths[0]
    growth = [r["subscription_revenue_growth"] for r in paths[1:]]
    assert len(growth) == len(paths) - 1
    _with_rule(monkeypatch, _rule("Subscription revenue growth", "lt", 99.0))
    (limit,) = dcf_readiness.thesis_limits("VEEV", ENGINE, synthetic.ACV_CORE)
    assert limit.tested and limit.since == 2
    assert limit.crossed["base"] == (2, pytest.approx(growth[0]))
    _with_rule(monkeypatch, _rule("Subscription revenue growth", "lt", -50.0))
    (limit,) = dcf_readiness.thesis_limits("VEEV", ENGINE, synthetic.ACV_CORE)
    assert limit.tested and not limit.crossed


def test_the_workbook_says_from_which_year_the_limit_is_tested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_rule(monkeypatch, _rule("Subscription revenue growth", "lt", 99.0))
    read = _read(_store(tmp_path, "core"), "core")
    (row,) = [
        x
        for x in read.under("Valuation", "Thesis limits a case crosses")
        if x.label.startswith("Subscription revenue growth")
    ]
    assert read.figure(row, 6) == "CROSSED"
    assert re.match(
        r"Tested from FY20\d\dE, the first year with a year before it\.", read.note(row)
    )
    assert _said(read, "Thesis limits crossed").startswith("Subscription revenue growth")


def test_a_measure_no_model_line_has_stays_untested(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_rule(monkeypatch, _rule("Net promoter score", "lt", 10.0))
    (limit,) = dcf_readiness.thesis_limits("VEEV", ENGINE, synthetic.ACV_CORE)
    assert not limit.tested and limit.since == 1


# --- multiples -----------------------------------------------------------------------------------


def _multiple(name: str, value: float, day: str, **detail: Any) -> dict[str, Any]:
    return {
        "series_key": f"valuation:NOW:{name}",
        "ticker": "NOW",
        "kind": "valuation",
        "observed_on": day,
        "value": value,
        "unit": "x",
        "currency": "USD",
        "publisher": "test",
        "detail_json": json.dumps(detail) if detail else None,
        "captured_at": f"{day}T00:00:00+00:00",
        "supersedes_id": None,
    }


FULL = {"months": 61, "low": 28.66, "high": 96.15, "median": 55.5}


@pytest.mark.parametrize(
    ("detail", "usual"), [(FULL, 55.5), ({"months": 61, "low": 28.66, "high": 96.15}, None)]
)
def test_the_own_trailing_multiple_has_its_full_history(
    tmp_path: Path, detail: dict[str, Any], usual: float | None
) -> None:
    store = _store(tmp_path)
    assert dcf_readiness.own_trailing(store, "NOW", kit.ON) is None
    store.add_series(
        [
            _multiple("trailing_pe", 42.47, kit.ON),
            _multiple("trailing_pe_percentile", 0.131, kit.ON, **detail),
        ]
    )
    store.commit()
    held = dcf_readiness.own_trailing(store, "NOW", kit.ON)
    assert held is not None and (held.now, held.low, held.high) == (42.47, 28.66, 96.15)
    assert held.usual == usual and held.span == "61 month-ends of the last 5 years"
    read = _read(store)
    trailing = "Own history, price over trailing GAAP earnings"
    for label, want in (
        ("Trailing multiple now", 42.47),
        ("Lowest of its month-ends", 28.66),
        ("Median of its month-ends", usual),
        ("Highest of its month-ends", 96.15),
        ("Share of month-ends at or below today's multiple", 0.131),
    ):
        assert read.figure(_row(read, "Valuation", trailing, label), 2) == want
    # The forward multiple keeps its own window: the two are never one series.
    own = dcf_readiness.own_multiple(store, "NOW", kit.ON)
    assert own.span.startswith("9 dates")


def test_a_history_of_another_day_is_not_joined_to_the_multiple(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.add_series(
        [
            _multiple("trailing_pe_percentile", 0.131, "2026-11-19", **FULL),
            _multiple("trailing_pe", 42.47, kit.ON),
        ]
    )
    store.commit()
    held = dcf_readiness.own_trailing(store, "NOW", kit.ON)
    assert held is not None and held.usual is None and held.share is None


def test_the_curated_sets_say_why_a_name_is_outside_the_median() -> None:
    now, veev = valuation.peer_set("NOW"), valuation.peer_set("VEEV")
    assert now["basis"] and veev["basis"]
    assert "workflow automation" in now["basis"] and "robotic process automation" in now["basis"]
    assert {"PEGA", "PATH"} <= {p["ticker"] for p in now["shown"]}
    assert veev["median"] == ["PTC", "CERT", "CRM", "DASTY"] and "life sciences" in veev["basis"]
    beside = {p["ticker"]: p["reason"] for p in veev["shown"]}
    assert {"PCOR", "ICLR", "MEDP", "OTEX", "ROP", "SAP", "NOW", "WDAY"} < set(beside)
    assert "FRSH" in {p["ticker"] for p in now["shown"]}
    # One rule for one name: its AI capex keeps it out of every application software median.
    for reasons in (beside, {p["ticker"]: p["reason"] for p in now["shown"]}):
        assert "AI" in reasons["ORCL"] and "capex distorts multiple" in reasons["ORCL"]


FLEET = ["NOW", "VEEV", "AMZN", "BKNG", "GOOGL", "MELI", "META", "NU", "NVO", "RBRK", "TSM", "UBER"]


@pytest.mark.parametrize("name", FLEET)
def test_a_covered_company_names_its_basis_and_who_is_beside_the_median(name: str) -> None:
    group = valuation.peer_set(name)
    beside = {p["ticker"]: p["reason"] for p in group["shown"]}
    assert group["basis"] and len(group["median"]) >= 3 and len(beside) >= 2
    assert not set(beside) & {*group["median"], name} and len(beside) == len(group["shown"])
    assert all(reason.endswith("; tested beside median") for reason in beside.values())


def test_the_workbook_states_what_the_median_holds(tmp_path: Path) -> None:
    read = _read(_store(tmp_path))
    row = _row(read, "Valuation", "Peers, price over forward earnings", "What the median holds")
    said = read.figure(row, 2)
    assert said.startswith("Large-cap enterprise workflow") and said.endswith("model.")


def test_the_lowest_and_highest_multiple_name_their_month_ends(tmp_path: Path) -> None:
    store = _store(tmp_path)
    days = {"low_on": "2022-09-30", "high_on": "2024-02-29"}
    days |= {"first_month": "2021-11-30", "last_month": "2026-11-20"}
    store.add_series(
        [
            _multiple("trailing_pe", 42.47, kit.ON),
            _multiple("trailing_pe_percentile", 0.131, kit.ON, **FULL, **days),
        ]
    )
    store.commit()
    read = _read(store)
    span = "61 month-ends of the last 5 years, 2021-11-30 to 2026-11-20 [s:"
    for label, start in (
        ("Lowest", f"At the close of 2022-09-30. {span}"),
        ("Median", span),
        ("Highest", f"At the close of 2024-02-29. {span}"),
    ):
        heading = "Own history, price over trailing GAAP earnings"
        assert read.note(_row(read, "Valuation", heading, f"{label} of its month-ends")).startswith(
            start
        )


def test_the_stored_median_stands_beside_only_a_median_of_the_same_names(tmp_path: Path) -> None:
    store = _store(tmp_path)
    members, _ = dcf_readiness.peers(store, "NOW", kit.ON)
    usable = [p for p in members if p.multiple is not None]
    names, cites = [p.ticker for p in usable], [p.cite for p in usable]
    early = dcf_readiness.stored_median(store, "NOW", "2020-01-01", usable)
    assert early == (None, "No median is stored")

    def told(value: float, **detail: Any) -> tuple[float | None, str]:
        row = _multiple("peer_forward_pe_median", value, kit.ON, **detail)
        store.add_series([row | {"captured_at": f"{kit.ON}T23:00:0{len(detail)}+00:00"}])
        store.commit()
        return dcf_readiness.stored_median(store, "NOW", kit.ON, usable)

    value, words = told(13.65, used=[*names, "OLD"], inputs=[*cites, "[s:1]"])
    assert value is None and "another set of names" in words and "OLD" in words
    value, words = told(16.26, used=names, inputs=["[s:1]"], missing=[])
    assert value == 16.26 and words.startswith("The same names, at their prices of")
    value, words = told(17.22, used=names[::-1], inputs=cites, missing=[], basis="Same kind")
    assert value == 17.22 and words.startswith("The same names and multiples. [s:")
    read = _read(store)
    heading = "Peers, price over forward earnings"
    row = _row(read, "Valuation", heading, "Median of the last market update")
    assert read.figure(row, 2) == 17.22 and read.note(row) == words
    assert dcf_readiness.members_of(read.note(_row(read, "Valuation", heading, "Median")))


# --- the thesis on the front page ----------------------------------------------------------------


def _front(read: Reading, label: str) -> Any:
    (row,) = [x for x in read.lines if x.tab == "How to Use" and x.label == label]
    return read.figure(row, 2)


def test_the_front_page_counts_only_the_limits_a_line_can_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit = dcf_readiness.Limit
    held = [limit("r0", "Margin", "Margin below 15%", {"bear": (3, 0.12)}, tested=True)]
    held += [limit(f"r{n}", "Growth", f"Growth below {n}%", {}, tested=True) for n in (1, 2)]
    blind = [limit(f"q{n}", "Churn", f"Churn above {n}%", {}, tested=False) for n in range(4)]
    for limits, words in (
        (held + blind, "1 of 3 tested limits crossed by the bear or base case (4 more not tested"),
        (held, "1 of 3 tested limits crossed by the bear or base case; see section 9"),
        (blind, "None of the 4 limits is tested: no line of the model measures them"),
        ([], "No thesis with limits is stored"),
    ):
        monkeypatch.setattr(dcf_readiness, "thesis_limits", _gives(limits))
        (tmp_path / str(len(limits))).mkdir()
        assert _front(_read(_store(tmp_path / str(len(limits)))), "Thesis limits").startswith(words)


def _judged(store: KernelStore, line: str, status: str, soft: int = 0) -> None:
    end = "2026-09-30"
    quarters = [[end, "Q3", 18.217, 7], ["2026-06-30", "Q2", 11.8636, 8]]
    row = {"issuer_id": store.issuer_id("NOW"), "checked_at": DAY, "line_key": line}
    row |= {"status": status, "period_end": end, "period_type": "Q3", "soft": soft}
    row["citations_json"] = json.dumps({"fact_ids": [7, 8], "quarters": quarters})
    store.insert_one("thesis_checks", row)
    store.commit()


def test_a_rule_the_reported_quarters_broke_is_on_the_front_page_and_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rules = {
        name: thesis.Rule(name, "FCF margin", "lt", 28.0, "percent", 2, "")
        for name in ("r1", "watch", "holds")
    }
    monkeypatch.setattr(thesis, "get", _gives(thesis.Thesis("NOW", "0" * 64, {}, rules)))
    monkeypatch.setattr(dcf_readiness, "do_not_trust", _gives([]))
    store = _store(tmp_path)
    assert dcf_readiness.broken_rules(store, "NOW", DAY) == []
    _judged(store, "holds", "met")
    assert _front(_read(store), "Thesis as reported").startswith("No rule is broken")
    for line, status, soft in (("r1", "broken", 0), ("case", "broken", 0), ("watch", "broken", 1)):
        _judged(store, line, status, soft=soft)
    (found,) = dcf_readiness.broken_rules(store, "NOW", DAY)
    assert found.rule_id == "r1" and found.words == "FCF margin below 28%"
    assert dcf_readiness.broken_rules(store, "NOW", "2026-09-01") == []
    read = _read(store)
    words = "BROKEN in Q3 to 2026-09-30: FCF margin below 28%: 18.22%. Read section 9"
    assert _front(read, "Thesis as reported").startswith(words)
    assert _said(read, "Thesis rule broken, as reported") == (
        "FCF margin below 28%: 18.22% in Q3 to 2026-09-30 [f:7], 11.86% in Q2 to 2026-06-30 [f:8]."
    )
    assert not [x for x in read.under("Valuation", OPEN) if x.label == "Open points"]


# --- a share count that the source gives as earnings per share -----------------------------------


def test_a_share_count_tagged_as_earnings_per_share_is_left_out_with_its_figure(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path, "core")
    _add_facts(store, "VEEV", "fin:net_income", "USD", [("2024-12-31", "FY", -171.5e6)])
    held = [("2023-12-31", "FY", 2.5), ("2024-12-31", "FY", 1_315_578.0)]
    _add_facts(store, "VEEV", "fin:eps_diluted", "USD/shares", held)
    income: dict[tuple[str, str | None], float] = {("2024-12-31", "FY"): -171.5e6}
    facts = dcf_readiness.reported(store, "VEEV", ["fin:eps_diluted"], DAY)
    kept, words = dcf_history._per_share(facts, income)  # pyright: ignore[reportPrivateUsage]
    assert [f.value for f in kept] == [2.5]  # without an income to test it, a figure stays
    assert "1,315,578 for 2024-12-31 [f:" in words
    whole = [f for f in facts if f.value == 2.5]
    income = {("2023-12-31", "FY"): 5e6}
    assert dcf_history._per_share(whole, income) == (whole, "")  # pyright: ignore[reportPrivateUsage]
