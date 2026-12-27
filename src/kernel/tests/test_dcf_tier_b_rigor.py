"""Tests for Tier-B DCF workbook rigor: FCFF mid-year stub timing, live three-case reverse
terminal checks, FCFF guidance wiring, foreign-currency revenue consensus, honest untested open
points, sensitivity scope notes, and period-consistent Historicals YTD/LTM.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest

from kernel import dcf, dcf_check, dcf_history, dcf_readiness, dcf_workbook
from kernel.dcf_book import MISSING
from kernel.dcf_reading import Reading, is_formula, is_number
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests import dcf_synthetic as synthetic

DAY = "2026-12-26"


def _row(read: Reading, tab: str, label: str) -> Any:
    (found,) = [x for x in read.lines if x.tab == tab and x.label == label]
    return found


def test_fcff_legacy_inputs_have_zero_engine_drift(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "ACME")
    row = kit.saved(store, "ACME", "fcff", dict(synthetic.FCFF), on=DAY)
    assert dcf.engine_drift(row) is None


def test_fcff_midyear_stub_timing_and_live_three_case_reverse_checks(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "ACME")
    val_date = dt.date(2026, 12, 26)
    bal_date = dt.date(2026, 9, 30)
    fye_date = dt.date(2027, 1, 30)
    inputs = {
        **synthetic.FCFF,
        "valuation_date": val_date.toordinal(),
        "balance_date": bal_date.toordinal(),
        "fiscal_year_end": fye_date.toordinal(),
        "ytd:quarters": 3.0,
        "ytd:fcf_m": 1_500.0,
        "ronic": 0.28,
        "long_run_g": 0.03,
        "fade_years": 8,
    }
    row = kit.saved(store, "ACME", "fcff", inputs, on=DAY)
    built = dcf_workbook.build(row, store, DAY)
    xlsx = tmp_path / "acme.xlsx"
    xlsx.write_bytes(built.content)
    read = Reading(built.content)

    # Zero Layer-1 blocks and zero engine drift
    report = dcf_check.check(store, row, xlsx, on=DAY)
    assert not report.blocks, [str(b) for b in report.blocks]
    assert dcf.engine_drift(row) is None

    # Fractional discount_years starts at (fye - val_date) / 365
    disc_row = _row(read, "Valuation", "Years to the flow")
    expected_t1 = (fye_date - val_date).days / 365.0
    assert read.figure(disc_row, 2) == pytest.approx(expected_t1, rel=1e-9)
    assert read.figure(disc_row, 3) == pytest.approx(expected_t1 + 1.0, rel=1e-9)
    assert is_formula(read.typed["Valuation", disc_row.number, 2])

    # Explicit terminal check inputs visible in Section 2
    assert read.figure(
        _row(read, "Valuation", "Return on new capital after the forecast"), 2
    ) == pytest.approx(0.28)
    assert read.figure(_row(read, "Valuation", "Growth in the long run"), 2) == pytest.approx(0.03)
    assert read.figure(_row(read, "Valuation", "Years for growth to fade"), 2) == pytest.approx(8)

    # Live formulas across Bear, Base, Bull for reverse terminal checks
    for label in (
        "Growth for ever that the exit value implies",
        "Low end of the supported range",
        "High end of the supported range",
        "Implied growth test",
        "Fade range test",
    ):
        r = _row(read, "Valuation", label)
        for col in (2, 3, 4):
            assert is_formula(read.typed["Valuation", r.number, col]), (label, col)
            assert read.figure(r, col) not in (None, MISSING), (label, col)

    # Sensitivity table centre matches active value per share
    centre_row = _row(read, "Valuation", "Sensitivity table")
    assert read.figure(centre_row, 2) == "OK"


def test_fcff_wires_guidance_lines_and_foreign_revenue_consensus(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "ACME")
    iid = store.issuer_id("ACME")
    assert iid is not None
    store.insert_rows(
        "documents",
        [{"id": 901, "issuer_id": iid, "kind": "earnings_release", "source": "test"}],
    )
    store.ensure_metrics([{"key": "claim:fin:revenue", "family": "kpi", "label": "guidance"}])
    bounds = {"comparator": "range", "low": 13.0e9, "high": 13.6e9, "formula": None, "span": "year"}
    store.insert_rows(
        "facts",
        [
            {
                "issuer_id": iid,
                "document_id": 901,
                "status": "admitted",
                "metric_key": "claim:fin:revenue",
                "period_end": "2026-12-31",
                "dims_json": json.dumps({"made": "2026-11-05", "span": "year"}),
                "value": 13.0e9,
                "text_value": json.dumps(bounds, sort_keys=True),
                "unit": "USD",
                "excerpt": "Full-year revenue is guided to $13,000 million to $13,600 million.",
                "speaker": "CFO",
                "kind": "management_claim",
            }
        ],
    )
    # Add reporting-currency revenue consensus and ADR USD EPS consensus
    store.add_series(
        [
            {
                "series_key": "consensus:ACME:revenue:2026-12-31",
                "ticker": "ACME",
                "kind": "consensus",
                "observed_on": DAY,
                "publisher": "test",
                "captured_at": f"{DAY}T00:00:00+00:00",
                "value": 13.5e9,
                "detail_json": json.dumps({"period_end": "2026-12-31", "trend": {"90": 13.2e9}}),
            },
            {
                "series_key": "consensus:ACME:eps:2026-12-31",
                "ticker": "ACME",
                "kind": "consensus",
                "observed_on": DAY,
                "publisher": "test",
                "captured_at": f"{DAY}T00:00:00+00:00",
                "value": 4.5,
                "detail_json": json.dumps({"period_end": "2026-12-31"}),
            },
        ]
    )
    store.commit()

    # Foreign-currency FCFF model (fx_to_usd != 1, adr_ratio != 1)
    inputs = {
        **synthetic.FCFF,
        "adr_ratio": 2.0,
        "fx_to_usd": 0.15,
        "price": 12.0,
        "fiscal_year_end": dt.date(2026, 12, 31).toordinal(),
    }
    row = kit.saved(store, "ACME", "fcff", inputs, on=DAY)
    built = dcf_workbook.build(row, store, DAY)
    read = Reading(built.content)

    # Revenue consensus populated and freshness is OK (not MISSING)
    street_rev = _row(read, "Valuation", "Revenue, consensus")
    assert read.figure(street_rev, 2) == pytest.approx(13_500.0)
    fresh_near = _row(read, "Valuation", "Consensus, first two years")
    assert read.figure(fresh_near, 5) == "OK"

    # EPS consensus stays guarded because of FX/ADR
    street_eps = _row(read, "Valuation", "Non-GAAP earnings per share, consensus")
    assert read.figure(street_eps, 2) is None

    # Guidance row populates base-case formula and evaluates OK/REVIEW
    g_rows = read.under("Valuation", "Company guidance for the first forecast year")
    rev_g = [r for r in g_rows if r.label == "Revenue"]
    assert len(rev_g) == 1
    assert is_formula(read.typed["Valuation", rev_g[0].number, 2])
    assert read.figure(rev_g[0], 6) in ("OK", "REVIEW")


def test_untested_limits_and_scope_note_for_sotp_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = kit.store_for(tmp_path, "ACME")
    limits = [
        dcf_readiness.Limit("r1", "Unmodeled KPI", "Unmodeled KPI below 10%", {}, tested=False),
    ]

    def _limits(*_args: Any, **_kw: Any) -> list[dcf_readiness.Limit]:
        return limits

    monkeypatch.setattr(dcf_readiness, "thesis_limits", _limits)
    row = kit.saved(store, "ACME", "fintech_sotp", dict(synthetic.FINTECH), on=DAY)
    built = dcf_workbook.build(row, store, DAY)
    read = Reading(built.content)

    # Open points does not misleadingly claim "None." when zero limits were tested
    lim_summary = _row(read, "Valuation", "Thesis limits crossed")
    assert read.figure(lim_summary, 2) == "Not tested (no matching model line)."

    # Scope note explains moved-case vs shared inputs
    scope = _row(read, "Valuation", "Scope of this list")
    assert "section 8" in str(read.figure(scope, 2)).lower()

    # How to Use stock compensation note matches fintech_sotp (no bogus "stated margins")
    sbc_row = _row(read, "How to Use", "Stock compensation")
    assert "stated margins" not in str(read.figure(sbc_row, 2)).lower()


def test_historicals_withholds_ytd_and_ltm_when_interim_quarter_missing(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "ACME")
    iid = store.issuer_id("ACME")
    assert iid is not None
    store.insert_rows(
        "documents",
        [{"id": 901, "issuer_id": iid, "kind": "sec_annual_report", "source": "sec_edgar"}],
    )
    # Revenue has FY2025 + Q1-Q3 2025 + Q1-Q3 2026 (rev_done = 3)
    # Gross profit has FY2025 + Q1-Q3 2025 + Q1 2026 + Q3 2026 (missing Q2 2026!)
    rev_facts = [
        ("2025-12-31", "FY", 10_000e6),
        ("2025-03-31", "Q1", 2_200e6),
        ("2025-06-30", "Q2", 2_400e6),
        ("2025-09-30", "Q3", 2_600e6),
        ("2026-03-31", "Q1", 3_000e6),
        ("2026-06-30", "Q2", 3_200e6),
        ("2026-09-30", "Q3", 3_400e6),
    ]
    gp_facts = [
        ("2025-12-31", "FY", 4_000e6),
        ("2025-03-31", "Q1", 880e6),
        ("2025-06-30", "Q2", 960e6),
        ("2025-09-30", "Q3", 1_040e6),
        ("2026-03-31", "Q1", 1_200e6),
        ("2026-09-30", "Q3", 1_360e6),  # Q2 missing!
    ]
    for mk, rows in (("fin:revenue", rev_facts), ("fin:gross_profit", gp_facts)):
        store.ensure_metrics([{"key": mk, "family": "financial", "label": mk.rpartition(":")[2]}])
        store.insert_rows(
            "facts",
            [
                {
                    "issuer_id": iid,
                    "document_id": 901,
                    "status": "admitted",
                    "metric_key": mk,
                    "period_end": end,
                    "period_type": ptype,
                    "dims_json": "{}",
                    "value": val,
                    "unit": "USD",
                    "raw_value_text": str(val),
                    "kind": "reported",
                    "extractor": "kernel.extract.test",
                }
                for end, ptype, val in rows
            ],
        )
    store.commit()

    inputs = {**synthetic.FCFF, "fiscal_year_end": dt.date(2026, 12, 31).toordinal()}
    row = kit.saved(store, "ACME", "fcff", inputs, on=DAY)
    built = dcf_workbook.build(row, store, DAY)
    read = Reading(built.content)

    rev_row = _row(read, "Historicals", "Revenue")
    gp_row = _row(read, "Historicals", "Gross profit")
    gm_row = _row(read, "Historicals", "Gross margin")

    assert read.figure(rev_row, dcf_history.YEAR_TO_DATE) == pytest.approx(9_600.0)
    assert is_number(read.figure(rev_row, dcf_history.LAST_TWELVE))
    # Gross profit & gross margin YTD and LTM must be n/a (not Q1/9M = 12.5%!)
    assert read.figure(gp_row, dcf_history.YEAR_TO_DATE) is None
    assert read.figure(gp_row, dcf_history.LAST_TWELVE) is None
    assert read.figure(gm_row, dcf_history.YEAR_TO_DATE) is None
    assert read.figure(gm_row, dcf_history.LAST_TWELVE) is None
