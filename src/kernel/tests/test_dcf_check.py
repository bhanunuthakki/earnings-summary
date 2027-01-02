"""Deterministic warnings for DCF exit math and strategic investments."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, cast

import pytest

from kernel import dcf, dcf_check
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests import dcf_synthetic as synthetic


@pytest.mark.parametrize("bear_g", [0.045, 0.0451])
def test_exit_growth_inversions_and_bear_reacceleration(tmp_path: Path, bear_g: float) -> None:
    with closing(kit.store_for(tmp_path, "ACME")) as store:
        row = kit.saved(store, "ACME", "fcff", synthetic.FCFF)
        detail = dcf.detail_of(row)
        exits = detail["outputs"]["exit"]
        exits["base"]["5"]["implied_g"] = 0.03
        exits["base"]["10"]["implied_g"] = 0.04
        exits["bear"]["5"]["implied_g"] = 0.03  # Equality is not an inversion.
        exits["bear"]["10"].update(implied_g=bear_g, revenue_growth=0.04)
        modified = cast(sqlite3.Row, {**dict(row), "detail_json": json.dumps(detail)})
        report = dcf_check.check_run(store, modified)
        assert report.ok
        assert [f.cells for f in report.flags if f.id == "W5"] == [
            ("run:exit:bear:10", "run:exit:base:10")
        ]
        assert any(f.id == "W6" for f in report.flags) == (bear_g > 0.045)

        for bear_y5, count in ((0.031, 1), (0.032, 1), (0.0321, 2)):
            exits["bear"]["5"]["implied_g"] = bear_y5
            modified = cast(sqlite3.Row, {**dict(row), "detail_json": json.dumps(detail)})
            assert sum(f.id == "W5" for f in dcf_check.check_run(store, modified).flags) == count


@pytest.mark.parametrize("gap", [-0.13, 0.12, 0.13])
def test_year5_pv_compares_unlevered_stub_and_matched_bridge_to_headline(
    tmp_path: Path, gap: float
) -> None:
    start = dt.date(2026, 7, 2).toordinal()
    inputs: dict[str, Any] = {
        **synthetic.FCFF,
        "terminal_basis": "EV/FCF",
        "beta": 1.3,
        "wacc_override": 0.10,
        "valuation_date": start,
        "fiscal_year_end": start + 183,
        "ytd:fcf_m": 2000,
        "adr_ratio": 4,
        "fx_to_usd": 0.2,
    }
    base = dcf.fcff(inputs)
    rows, wacc = base["rows"], 0.10
    stub, bridge = 183 / 365, inputs["cash_m"] - inputs["total_debt_m"]
    headline = base["value_per_share"]
    target_price = headline * (1 + gap)
    # Solve the Year-5 multiple for the stated PV using the exact dated unlevered flows.
    pv_fcf = sum(
        (r["fcf"] - (2000 if k == 0 else 0)) / (1.10 ** (stub + k)) for k, r in enumerate(rows[:5])
    )
    ev5 = (target_price * inputs["diluted_shares_m"] / 0.8 - bridge - pv_fcf) * (
        (1 + wacc) ** (stub + 4)
    )
    inputs["exit_multiple_y5"] = ev5 / rows[4]["fcf"]
    with closing(kit.store_for(tmp_path, "ACME")) as store:
        row = kit.saved(store, "ACME", "fcff", inputs)
        exit5 = dcf.detail_of(row)["outputs"]["exit"]["base"]["5"]
        assert exit5["exit_ev_m"] == pytest.approx(ev5)
        report = dcf_check.check_run(store, row)
    assert report.ok
    flags = [f for f in report.flags if f.id == "W7"]
    if abs(gap) > 0.12:
        assert len(flags) == 1
        assert f"{target_price:,.2f} per share" in flags[0].words
        assert f"{headline:,.2f}" in flags[0].words
    else:
        assert not flags


@pytest.mark.parametrize(
    ("engine", "updates", "legacy", "warns"),
    [
        (
            "fcff",
            {"terminal_method": "Perpetuity", "terminal_growth_g": 0.0, "exit_multiple_y5": 2.0},
            False,
            False,
        ),
        ("fcff", {"exit_multiple": 1.0}, False, False),
        ("fcff", {"exit_multiple_y5": 2.0}, True, False),
        ("driver:acv", {"base:exit_multiple_y5": 2.0}, False, True),
        ("driver:acv", {"base:exit_multiple_y5": 2.0}, True, False),
    ],
)
def test_year5_warning_requires_a_current_exit_assumption(
    tmp_path: Path, engine: str, updates: dict[str, Any], legacy: bool, warns: bool
) -> None:
    inputs = {**(synthetic.FCFF if engine == "fcff" else synthetic.ACV), **updates}
    if engine == "driver:acv":
        inputs.update({"bear:exit_multiple_y5": 2.0, "bull:exit_multiple_y5": 2.0})
    with closing(kit.store_for(tmp_path, "ACME")) as store:
        row = kit.saved(store, "ACME", engine, inputs)
        detail = dcf.detail_of(row)
        exit5 = detail["outputs"]["exit"]["base"]["5"]
        if legacy:
            exit5.pop("implied_exit_pe")
            exit5["exit_ev_m"] *= 100  # Old exit EV is not a valid basis for the check.
            row = cast(sqlite3.Row, {**dict(row), "detail_json": json.dumps(detail)})
        assert any(f.id == "W7" for f in dcf_check.check_run(store, row).flags) is warns


@pytest.mark.parametrize(
    ("note", "amount", "warns"),
    [
        ("Strategic investments are included.", 2434, True),
        ("Equity stakes add $2.4B.", 2434, False),
        ("Equity stakes add $2B.", 2434, True),
        ("Equity stakes add $1B.", 2434, True),
        ("Strategic investments are included. Revenue is $2.4B.", 2434, True),
        ("", 1, False),
    ],
)
def test_material_strategic_investments_require_amount_disclosure(
    tmp_path: Path, note: str, amount: float, warns: bool
) -> None:
    inputs = {**synthetic.ACV, "strategic_investments_m": amount}
    source = {
        "from_facts": {"strategic_investments_m": "[f:1]"},
        "assumption_pass": {"prose": {"narrative": note}},
    }
    with closing(kit.store_for(tmp_path, "NOW")) as store:
        row = kit.saved(store, "NOW", "driver:acv", inputs, source=source)
        report = dcf_check.check_run(store, row)
    assert report.ok
    flags = [f for f in report.flags if f.id == "W8"]
    assert bool(flags) == warns
    if warns:
        impact = amount / inputs["diluted_shares_m"] * inputs["adr_ratio"] * inputs["fx_to_usd"]
        assert "2,434m" in flags[0].words and f"{impact:,.2f} per share" in flags[0].words


@pytest.mark.parametrize(
    ("amount", "warns"),
    [
        ("NT$2.4B", False),
        ("TWD 2.4 billion", False),
        ("2.4 billion TWD", False),
        ("$2.4B", True),
        ("US$2.4B", True),
        ("2.4 billion USD", True),
    ],
)
def test_strategic_disclosure_matches_reporting_not_quote_currency(
    tmp_path: Path, amount: str, warns: bool
) -> None:
    inputs = {**synthetic.ACV, "strategic_investments_m": 2434}
    source = {"note": f"Equity stakes add {amount}.", "quote_currency": "USD"}
    with closing(kit.store_for(tmp_path, "ACME")) as store:
        store.ensure_metrics([{"key": "fin:revenue", "family": "financial", "label": "Revenue"}])
        store.insert_rows(
            "facts",
            [
                {
                    "issuer_id": 1,
                    "metric_key": "fin:revenue",
                    "period_end": "2025-12-31",
                    "period_type": "FY",
                    "kind": "reported",
                    "value": 100_000.0,
                    "unit": "TWD_m",
                    "currency": "TWD",
                    "status": "admitted",
                }
            ],
        )
        row = kit.saved(store, "ACME", "driver:acv", inputs, source=source)
        assert dcf.detail_of(row)["history"]["currency"] == "TWD"
        report = dcf_check.check_run(store, row)
    assert any(f.id == "W8" for f in report.flags) is warns


@pytest.mark.parametrize(("multiple", "warns"), [(15.0, False), (18.0, True)])
def test_a_preview_of_an_fcff_run_gets_the_year5_pv_flag(multiple: float, warns: bool) -> None:
    run = dcf.run("fcff", synthetic.FCFF | {"exit_multiple_y5": multiple})
    flags = dcf_check.preview_flags("ACME", "fcff", {**run, "source": {}})
    assert any(f.id == "W7" for f in flags) is warns


def test_a_discrete_year5_multiple_is_checked_for_inversion_at_its_own_horizon() -> None:
    run = dcf.run("fcff", synthetic.FCFF | {"exit_multiple_y5": 18.0})
    exits = run["outputs"]["exit"]

    def inverted() -> list[tuple[str, ...]]:
        found = dcf_check.preview_flags("ACME", "fcff", {**run, "source": {}})
        return [f.cells for f in found if f.id == "W5" or (f.id == "N3" and "implied_g" in f.words)]

    for horizon in ("5", "10"):
        exits["bear"][horizon]["implied_g"] = exits["base"][horizon]["implied_g"]
    assert inverted() == []
    exits["bear"]["5"]["implied_g"] += 0.01
    assert inverted() == [("run:exit:bear:5", "run:exit:base:5")]
