"""Tests for unified dcf_history.model_history, XBRL ladders, MELI release lines, and lean checks."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

from kernel import (
    dcf,
    dcf_check,
    dcf_drivers,
    dcf_judge,
    extract,
    release,
    tables,
)
from kernel.store import KernelStore
from kernel.tests.test_dcf_drivers import SETS

M = 1_000_000.0


def test_three_new_xbrl_ladders_have_no_tag_collisions() -> None:
    ladders = extract.ladders()
    new_names = {
        "sales_and_marketing",
        "general_and_administrative",
        "provision_for_doubtful_accounts",
    }
    by_name = {str(item["line_item"]): item for item in ladders}
    assert new_names <= set(by_name)
    other_tags = {
        (str(t), str(tag))
        for item in ladders
        if str(item["line_item"]) not in new_names
        for t, tag in item["rungs"]
    }
    new_tags: dict[tuple[str, str], str] = {}
    for name in new_names:
        for t, tag in by_name[name]["rungs"]:
            key = (str(t), str(tag))
            assert key not in other_tags, f"New ladder {name} collides with existing tag {key}"
            assert key not in new_tags, f"Duplicate tag {key} across {new_tags[key]} and {name}"
            new_tags[key] = name


def test_meli_release_lines_extract_operating_drivers_cleanly() -> None:
    html = """
    <html><body>
    <p>Key Operating Metrics (in $ millions)</p>
    <table>
      <tr><td></td><td>Three Months Ended September 30, 2026</td><td>Three Months Ended September 30, 2025</td></tr>
      <tr><td>Gross merchandise volume (GMV)</td><td>$ 16,500</td><td>$ 12,800</td></tr>
      <tr><td>Total payment volume (TPV)</td><td>$ 71,200</td><td>$ 50,700</td></tr>
    </table>
    <p>Net Revenues by Business (in $ millions)</p>
    <table>
      <tr><td></td><td>Three Months Ended September 30, 2026</td><td>Three Months Ended September 30, 2025</td></tr>
      <tr><td>Commerce</td><td>$ 5,600</td><td>$ 4,100</td></tr>
      <tr><td>Fintech</td><td>$ 4,400</td><td>$ 3,200</td></tr>
    </table>
    <p>Credit Portfolio (in $ millions)</p>
    <table>
      <tr><td></td><td>As of September 30, 2026</td><td>As of December 31, 2025</td></tr>
      <tr><td>Total credit portfolio</td><td>$ 11,000</td><td>$ 6,570</td></tr>
    </table>
    <p>Non-GAAP Reconciliation (in $ millions)</p>
    <table>
      <tr><td></td><td>Three Months Ended September 30, 2026</td><td>Three Months Ended September 30, 2025</td></tr>
      <tr><td>Adjusted free cash flow</td><td>$ 420</td><td>$ 310</td></tr>
    </table>
    </body></html>
    """
    parsed = tables.parse(html)
    rows = release.facts_from_tables(
        parsed,
        list(range(1, len(parsed) + 1)),
        ticker="MELI",
        issuer_id=1,
        document_id=2,
        captured_at="2026-11-05T00:00:00+00:00",
        fye_month=12,
    )
    by_metric = {(r["metric_key"], r["period_end"], r["period_type"]): r["value"] for r in rows}
    assert by_metric[("kpi:MELI:gmv", "2026-09-30", "Q3")] == pytest.approx(16_500 * M)
    assert by_metric[("kpi:MELI:tpv", "2026-09-30", "Q3")] == pytest.approx(71_200 * M)
    assert by_metric[("kpi:MELI:commerce_revenue", "2026-09-30", "Q3")] == pytest.approx(5_600 * M)
    assert by_metric[("kpi:MELI:fintech_revenue", "2026-09-30", "Q3")] == pytest.approx(4_400 * M)
    assert by_metric[("kpi:MELI:credit_portfolio", "2026-09-30", "Q3")] == pytest.approx(11_000 * M)
    assert by_metric[("kpi:MELI:adjusted_fcf", "2026-09-30", "Q3")] == pytest.approx(420 * M)


def test_meli_spec_has_exit_multiple_y5_and_historical_metrics() -> None:
    spec = dcf_drivers.load_spec("MELI")
    assert spec is not None
    assert any(v.key == "exit_multiple_y5" for v in spec.levers)
    hm = dict(spec.historical_metrics)
    assert hm["seg_a_volume"] == "kpi:MELI:gmv"
    assert hm["opex_provision"] == "fin:provision_for_doubtful_accounts"
    assert hm["adjusted_fcf"] == "kpi:MELI:adjusted_fcf"
    # Legacy MELI inputs without exit_multiple_y5 still pass spec_check
    dcf_drivers.spec_check(spec, "driver:take_rate", SETS["MELI"])


def _seed_meli_store(
    tmp_path: Path, *, q_count: int = 3, add_break: bool = False
) -> tuple[KernelStore, sqlite3.Row]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    store = KernelStore.create(tmp_path / "meli.db")
    store.insert_rows(
        "issuers", [{"id": 1, "ticker": "MELI", "list_type": "portfolio", "name": "MercadoLibre"}]
    )
    store.insert_rows(
        "documents",
        [{"id": 900, "issuer_id": 1, "kind": "sec_annual_report", "source": "sec_edgar"}],
    )
    metrics = [
        "fin:revenue",
        "kpi:MELI:commerce_revenue",
        "kpi:MELI:fintech_revenue",
        "kpi:MELI:gmv",
        "kpi:MELI:tpv",
        "kpi:MELI:credit_portfolio",
        "fin:cost_of_revenue",
        "fin:gross_profit",
        "fin:sales_and_marketing",
        "fin:research_and_development",
        "fin:general_and_administrative",
        "fin:provision_for_doubtful_accounts",
        "fin:operating_income",
        "fin:net_cash_from_operating",
        "fin:capital_expenditure",
        "fin:stock_based_compensation",
        "kpi:MELI:adjusted_fcf",
        "basis:break",
    ]
    store.ensure_metrics(
        [
            {"key": k, "family": "financial" if k.startswith("fin:") else "kpi", "label": k}
            for k in metrics
        ]
    )

    fact_rows: list[dict[str, Any]] = []

    def add_fact(
        mk: str,
        end: str,
        ptype: str,
        val: float | None,
        *,
        unit: str = "USD",
        text: str | None = None,
    ) -> None:
        fact_rows.append(
            {
                "issuer_id": 1,
                "document_id": 900,
                "kind": "reported",
                "metric_key": mk,
                "period_end": end,
                "period_type": ptype,
                "value": val,
                "text_value": text,
                "unit": unit,
                "dims_json": "{}",
                "excerpt": text or mk,
                "extractor": "test",
                "status": "admitted",
            }
        )

    # 5 FYs: 2021..2025 (SETS["MELI"] has fiscal_year_end = 2026-12-31)
    for yr_idx, yr in enumerate((2021, 2022, 2023, 2024, 2025)):
        end = f"{yr}-12-31"
        rev = (10_000.0 + yr_idx * 4_000.0) * M
        comm = rev * 0.56
        fint = rev - comm
        gp = rev * 0.45
        sm, rd, ga, prov = rev * 0.11, rev * 0.08, rev * 0.04, rev * 0.12
        ebit = gp - sm - rd - ga - prov
        for mk, mv in (
            ("fin:revenue", rev),
            ("kpi:MELI:commerce_revenue", comm),
            ("kpi:MELI:fintech_revenue", fint),
            ("kpi:MELI:gmv", comm * 4.5),
            ("kpi:MELI:tpv", fint * 15.0),
            ("kpi:MELI:credit_portfolio", rev * 0.30),
            ("fin:cost_of_revenue", rev - gp),
            ("fin:gross_profit", gp),
            ("fin:sales_and_marketing", sm),
            ("fin:research_and_development", rd),
            ("fin:general_and_administrative", ga),
            ("fin:provision_for_doubtful_accounts", prov),
            ("fin:operating_income", ebit),
            ("fin:net_cash_from_operating", rev * 0.18),
            ("fin:capital_expenditure", -rev * 0.04),
            ("fin:stock_based_compensation", rev * 0.005),
            ("kpi:MELI:adjusted_fcf", rev * 0.05),
        ):
            add_fact(mk, end, "FY", mv)

    q_ends_25 = [("2025-03-31", "Q1"), ("2025-06-30", "Q2"), ("2025-09-30", "Q3")]
    q_ends_26 = [("2026-03-31", "Q1"), ("2026-06-30", "Q2"), ("2026-09-30", "Q3")][:q_count]
    for q_list, base_rev in ((q_ends_25, 6_000.0 * M), (q_ends_26, 8_000.0 * M)):
        for end, qt in q_list:
            rev = base_rev
            comm = rev * 0.56
            fint = rev - comm
            gp = rev * 0.45
            sm, rd, ga, prov = rev * 0.11, rev * 0.08, rev * 0.04, rev * 0.12
            ebit = gp - sm - rd - ga - prov
            for mk, mv in (
                ("fin:revenue", rev),
                ("kpi:MELI:commerce_revenue", comm),
                ("kpi:MELI:fintech_revenue", fint),
                ("kpi:MELI:gmv", comm * 4.5),
                ("kpi:MELI:tpv", fint * 15.0),
                ("kpi:MELI:credit_portfolio", rev * 1.1),
                ("fin:cost_of_revenue", rev - gp),
                ("fin:gross_profit", gp),
                ("fin:sales_and_marketing", sm),
                ("fin:research_and_development", rd),
                ("fin:general_and_administrative", ga),
                ("fin:provision_for_doubtful_accounts", prov),
                ("fin:operating_income", ebit),
                ("fin:net_cash_from_operating", rev * 0.18),
                ("fin:capital_expenditure", -rev * 0.04),
                ("fin:stock_based_compensation", rev * 0.005),
                ("kpi:MELI:adjusted_fcf", rev * 0.05),
            ):
                add_fact(mk, end, qt, mv)

    if add_break:
        add_fact(
            "basis:break",
            "2024-03-31",
            "Q1",
            None,
            unit="text",
            text="Q1 2024 revenue reclassification of shipping and interest income",
        )

    store.insert_rows("facts", fact_rows)
    store.commit()
    inputs = {
        **SETS["MELI"],
        "bear:exit_multiple_y5": 10.0,
        "base:exit_multiple_y5": 12.0,
        "bull:exit_multiple_y5": 15.0,
    }
    source = {
        "assumption_pass": {
            "model": "gemini-4-neon-high",
            "reasoning": "Growth decelerates cleanly from 5Y trend.",
            "records": [
                {
                    "field": "sales_marketing",
                    "anchor_class": "calculation",
                    "anchor": "Adjusted from GAAP S&M excluding D&A depreciation.",
                    "confidence": "medium",
                }
            ],
        }
    }
    row = dcf.save(store, "MELI", "driver:take_rate", inputs, on="2026-11-21", source=source)
    store.commit()
    return store, row


seed_meli_store = _seed_meli_store


def test_model_history_implied_q4_split_opex_and_break_propagation(tmp_path: Path) -> None:
    store3, row3 = _seed_meli_store(tmp_path / "q3", q_count=3, add_break=True)
    detail3 = json.loads(row3["detail_json"])
    hist = detail3["history"]
    assert hist["columns"] == ["fy_4", "fy_3", "fy_2", "fy_1", "fy_0", "ltm", "implied_q4"]
    rows_by_key = {r["key"]: r for r in hist["rows"]}
    assert rows_by_key["revenue"]["cells"]["implied_q4"]["tier"] == "inferred"
    assert rows_by_key["adjusted_fcf"]["definition_id"] == "adjusted_fcf"
    assert rows_by_key["owner_fcf"]["definition_id"] == "owner_levered_fcf"
    g24 = rows_by_key["revenue_growth"]["cells"]["fy_1"]
    assert g24["value"] is None and g24["tier"] == "missing" and g24["break_id"] is not None
    report = dcf_check.check_run(store3, row3)
    assert report.ok and not report.blocks
    store3.close()

    store2, row2 = _seed_meli_store(tmp_path / "q2", q_count=2, add_break=False)
    hist2 = json.loads(row2["detail_json"])["history"]
    assert "implied_q4" not in hist2["columns"]
    assert dcf_check.check_run(store2, row2).ok
    store2.close()


def _tamper(row: sqlite3.Row, fn: Callable[[dict[str, Any]], Any]) -> sqlite3.Row:
    detail = cast(dict[str, Any], json.loads(row["detail_json"]))
    fn(detail)
    return cast(sqlite3.Row, {**dict(row), "detail_json": json.dumps(detail)})


def test_history_checks_and_non_usd_currency_labeling(tmp_path: Path) -> None:
    store, row = _seed_meli_store(tmp_path / "usd", q_count=3, add_break=False)
    assert dcf_check.check_run(store, row).ok

    def by_key(d: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return {r["key"]: r for r in d["history"]["rows"]}

    # Builder invariants (unit-tested on model_history output, not redundant runtime gates)
    detail = json.loads(row["detail_json"])
    assert detail["history"]["currency"] == "USD"
    rev_cells = by_key(detail)["revenue"]["cells"]
    assert rev_cells["ltm"]["value"] == pytest.approx(
        rev_cells["fy_0"]["value"] + rev_cells["ytd"]["value"] - rev_cells["prior_ytd"]["value"]
    )
    assert rev_cells["implied_q4"]["value"] == pytest.approx(
        detail["outputs"]["rows"][0]["revenue"] - rev_cells["ytd"]["value"]
    )
    assert by_key(detail)["gross_margin"]["cells"]["fy_0"]["tier"] == "derived"

    # E1: unresolved reported cite blocks
    bad_e1 = _tamper(
        row, lambda d: by_key(d)["revenue"]["cells"]["fy_0"].update({"cites": ["[f:999999]"]})
    )
    assert "E1" in {f.id for f in dcf_check.check_run(store, bad_e1).blocks}

    # M3: segments don't sum to total revenue
    bad_m3 = _tamper(
        row, lambda d: by_key(d)["seg_a_revenue"]["cells"]["fy_0"].update({"value": 1.0})
    )
    assert "M3" in {f.id for f in dcf_check.check_run(store, bad_m3).blocks}

    # M4: EBIT bridge doesn't tie (GP - S&M - R&D - G&A - Provision != EBIT)
    bad_m4 = _tamper(row, lambda d: by_key(d)["ebit"]["cells"]["fy_0"].update({"value": 1.0}))
    assert "M4" in {f.id for f in dcf_check.check_run(store, bad_m4).blocks}

    # W1: implied_q4 missing when 3 YTD quarters + FY1E exist, or wrong tier
    bad_w1_missing = _tamper(
        row,
        lambda d: d["history"].update({"columns": ["fy_4", "fy_3", "fy_2", "fy_1", "fy_0", "ltm"]}),
    )
    assert "W1" in {f.id for f in dcf_check.check_run(store, bad_w1_missing).flags}
    bad_w1_tier = _tamper(
        row, lambda d: by_key(d)["revenue"]["cells"]["implied_q4"].update({"tier": "derived"})
    )
    assert "W1" in {f.id for f in dcf_check.check_run(store, bad_w1_tier).flags}

    # Packet_run includes history once and omits internal ytd/prior_ytd
    pkt = dcf_judge.packet_run(store, row, on="2026-11-21")
    assert "Historical record (tiers, definitions, breaks)" in pkt.text
    assert '"prior_ytd"' not in pkt.run_fields["run:history:revenue"]
    store.close()

    # Non-USD issuer (e.g. TWD / CHF) must NOT be mislabeled usd_m
    twd_store = KernelStore.create(tmp_path / "twd.db")
    twd_store.insert_rows(
        "issuers", [{"id": 1, "ticker": "TSM", "list_type": "portfolio", "name": "TSMC"}]
    )
    twd_store.insert_rows(
        "documents",
        [{"id": 901, "issuer_id": 1, "kind": "sec_annual_report", "source": "sec_edgar"}],
    )
    twd_store.ensure_metrics([{"key": "fin:revenue", "family": "financial", "label": "Revenue"}])
    twd_store.insert_rows(
        "facts",
        [
            {
                "issuer_id": 1,
                "document_id": 901,
                "kind": "reported",
                "metric_key": "fin:revenue",
                "period_end": "2025-12-31",
                "period_type": "FY",
                "value": 2_894_308.0 * M,
                "unit": "TWD",
                "currency": "TWD",
                "dims_json": "{}",
                "excerpt": "TWD revenue",
                "extractor": "test",
                "status": "admitted",
            }
        ],
    )
    twd_store.commit()
    from kernel import dcf_history

    twd_hist = dcf_history.model_history(
        twd_store, "TSM", "driver:wafer", SETS["MELI"], on="2026-11-21"
    )
    assert twd_hist["currency"] == "TWD"
    rev_row = next(r for r in twd_hist["rows"] if r["key"] == "revenue")
    assert rev_row["unit"] == "twd_m"
    assert rev_row["cells"]["fy_0"]["value"] == pytest.approx(2_894_308.0)
    twd_store.close()


def test_year_end_break_and_q1_kpi_without_q1_revenue_stay_aligned(tmp_path: Path) -> None:
    # B2: q_count=0 with a break inside FY0 (2025) must pass H5 because LTM mirrors FY0 directly
    store0, _ = _seed_meli_store(tmp_path / "q0", q_count=0, add_break=False)
    store0.insert_rows(
        "facts",
        [
            {
                "issuer_id": 1,
                "document_id": 900,
                "kind": "reported",
                "metric_key": "basis:break",
                "period_end": "2025-06-30",
                "period_type": "Q2",
                "value": None,
                "text_value": "Mid-2025 policy change",
                "unit": "text",
                "dims_json": "{}",
                "excerpt": "Mid-2025 policy change",
                "extractor": "test",
                "status": "admitted",
            }
        ],
    )
    store0.commit()
    row0 = dcf.save(
        store0,
        "MELI",
        "driver:take_rate",
        SETS["MELI"],
        on="2026-01-15",
        source={"kind": "year_end_test"},
    )
    store0.commit()
    rep0 = dcf_check.check_run(store0, row0)
    assert rep0.ok and not rep0.blocks
    store0.close()

    # B1: Q1 KPIs admitted before Q1 fin:revenue must NOT roll LTM forward past FY0
    store1, _ = _seed_meli_store(tmp_path / "q1_kpi", q_count=0, add_break=False)
    store1.insert_rows(
        "facts",
        [
            {
                "issuer_id": 1,
                "document_id": 900,
                "kind": "reported",
                "metric_key": "kpi:MELI:commerce_revenue",
                "period_end": "2026-03-31",
                "period_type": "Q1",
                "value": 9_000.0 * M,
                "unit": "USD",
                "dims_json": "{}",
                "excerpt": "q1",
                "extractor": "test",
                "status": "admitted",
            },
            {
                "issuer_id": 1,
                "document_id": 900,
                "kind": "reported",
                "metric_key": "kpi:MELI:fintech_revenue",
                "period_end": "2026-03-31",
                "period_type": "Q1",
                "value": 7_000.0 * M,
                "unit": "USD",
                "dims_json": "{}",
                "excerpt": "q1",
                "extractor": "test",
                "status": "admitted",
            },
        ],
    )
    store1.commit()
    row1 = dcf.save(
        store1,
        "MELI",
        "driver:take_rate",
        SETS["MELI"],
        on="2026-04-20",
        source={"kind": "kpi_ahead_of_rev"},
    )
    store1.commit()
    hist1 = {r["key"]: r for r in json.loads(row1["detail_json"])["history"]["rows"]}
    assert hist1["seg_a_revenue"]["cells"]["ltm"]["end"] == hist1["revenue"]["cells"]["ltm"]["end"]
    assert dcf_check.check_run(store1, row1).ok
    store1.close()


def test_m3_flags_partial_segment_mapping_without_blocking(tmp_path: Path) -> None:
    """When a spec declares segments that lack historical_metrics rows (e.g. AMZN), M3 emits a
    visible flag instead of a false total-revenue mismatch block — including when ALL declared
    segments are unmapped."""
    store, row = _seed_meli_store(tmp_path)
    # Partial mapping: drop seg_a_revenue while keeping overlay_revenue
    partial = _tamper(
        row,
        lambda d: d["history"].__setitem__(
            "rows", [r for r in d["history"]["rows"] if r["key"] != "seg_a_revenue"]
        ),
    )
    rep = dcf_check.check_run(store, partial)
    assert "M3" not in {f.id for f in rep.blocks}
    assert any(f.id == "M3" and "missing history" in f.words for f in rep.flags)

    # All declared segments unmapped: drop both seg_a_revenue and overlay_revenue
    none_mapped = _tamper(
        row,
        lambda d: d["history"].__setitem__(
            "rows",
            [
                r
                for r in d["history"]["rows"]
                if r["key"] not in ("seg_a_revenue", "overlay_revenue")
            ],
        ),
    )
    rep_all = dcf_check.check_run(store, none_mapped)
    assert "M3" not in {f.id for f in rep_all.blocks}
    assert any(f.id == "M3" and "seg_a_revenue" in f.words for f in rep_all.flags)
    store.close()


def test_history_ytd_margins_and_scale_millions_guards_non_currency_units(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from kernel import dcf_history

    store, row = _seed_meli_store(tmp_path, q_count=3, add_break=False)
    detail = json.loads(row["detail_json"])
    rows_by_key = {r["key"]: r for r in detail["history"]["rows"]}
    # Derived ratios include like-for-like YTD and prior_ytd margins
    for ratio_key in ("gross_margin", "ebit_margin", "seg_a_take_rate"):
        cells = rows_by_key[ratio_key]["cells"]
        assert "ytd" in cells and "prior_ytd" in cells
        assert cells["ytd"]["value"] is not None and cells["prior_ytd"]["value"] is not None
    assert rows_by_key["gross_margin"]["cells"]["ytd"]["value"] == pytest.approx(0.45)
    assert rows_by_key["ebit_margin"]["cells"]["ytd"]["value"] == pytest.approx(0.10)
    store.close()

    # scale_millions scales currency units and leaves ratios/counts untouched
    assert dcf_history.scale_millions(
        SimpleNamespace(value=2_500_000_000.0, unit="USD")
    ) == pytest.approx(2500.0)
    assert dcf_history.scale_millions(SimpleNamespace(value=2500.0, unit="usd_m")) == pytest.approx(
        2500.0
    )
    assert dcf_history.scale_millions(SimpleNamespace(value=2.5, unit="billions")) == pytest.approx(
        2500.0
    )
    assert dcf_history.scale_millions(
        SimpleNamespace(value=2_500_000.0, unit="thousands")
    ) == pytest.approx(2500.0)
    for unit, val in (
        ("pct", 18.5),
        ("bps", 120.0),
        ("ratio", 0.42),
        ("count", 500.0),
        ("days", 45.0),
        ("usd_per_share", 6.25),
    ):
        assert dcf_history.scale_millions(SimpleNamespace(value=val, unit=unit)) == pytest.approx(
            val
        )
    assert not hasattr(dcf_history, "in_units")


def test_scale_millions_handles_actual_unit_with_currency() -> None:
    from types import SimpleNamespace

    from kernel import dcf_history

    fact_actual = SimpleNamespace(value=17_884_000_000.0, unit="actual", currency="USD")
    assert dcf_history.scale_millions(fact_actual) == pytest.approx(17_884.0)
    fact_actual_no_ccy = SimpleNamespace(value=100.0, unit="actual", currency=None)
    assert dcf_history.scale_millions(fact_actual_no_ccy) == pytest.approx(100.0)
    fact_count = SimpleNamespace(value=13_600_000.0, unit="count", currency="USD")
    assert dcf_history.scale_millions(fact_count) == pytest.approx(13_600_000.0)
    fact_eps = SimpleNamespace(value=12.5, unit="usd_per_share", currency="USD")
    assert dcf_history.scale_millions(fact_eps) == pytest.approx(12.5)
    fact_pct = SimpleNamespace(value=0.42, unit="percent", currency="USD")
    assert dcf_history.scale_millions(fact_pct) == pytest.approx(0.42)
    fact_m = SimpleNamespace(value=1_500.0, unit="usd_m", currency="USD")
    assert dcf_history.scale_millions(fact_m) == pytest.approx(1_500.0)
