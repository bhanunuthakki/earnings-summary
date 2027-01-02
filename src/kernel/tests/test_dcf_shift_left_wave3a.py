"""Regression and contract tests for Shift-Left Wave 3a (4 issuer-neutral fixes).

Covers:
1. Tight, per-table incremental re-extraction in ``extract.reread_release`` (``metrics`` filter,
   segment skip, per-table stability) and ``kernel feeds releases`` (``--since``, ``--metric``).
2. Recent-IPO DCF presentation view gate in ``dcf_view_check`` (``min(2, available_fys)``).
3. Diagnostics effective RONIC (``ronic`` + ``ronic_effective``) and ``bear_late_roic_inversion``
   in ``dcf_diagnostics``.
4. Stale filing cash guard in ``dcf_check`` ``K4`` (``> 180`` days vs ``balance_date``/``as_of``
   with primary ``[p:id]``/``[f:id]`` citation in ``why["cash_m"]``).
"""

from __future__ import annotations

import datetime as dt
import json
import re
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from kernel import (
    __main__ as kernel_cli,
)
from kernel import (
    acquire,
    calc,
    dcf_check,
    dcf_diagnostics,
    dcf_view_check,
    extract,
    release,
    segments,
    tables,
)
from kernel.store import KernelStore
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests import dcf_synthetic as synthetic
from kernel.tests.test_dcf_drivers import SETS

ON = kit.ON


def _by_id(report: dcf_check.Report, check_id: str) -> list[dcf_check.Finding]:
    return [f for f in report.findings if f.id == check_id]


def _add_fact(
    store: KernelStore,
    ticker: str,
    metric_key: str,
    period_end: str,
    period_type: str,
    value: float,
    *,
    unit: str = "USD",
    currency: str = "USD",
) -> int:
    issuer_id = store.issuer_id(ticker)
    assert issuer_id is not None
    if store.in_transaction:
        store.commit()
    store.begin()
    store.ensure_metrics([{"key": metric_key, "family": "financial", "label": metric_key}])
    doc_id = store.insert_one(
        "documents",
        {"issuer_id": issuer_id, "kind": "sec_annual_report", "source": "sec_edgar"},
    )
    fid = store.insert_one(
        "facts",
        {
            "issuer_id": issuer_id,
            "document_id": doc_id,
            "metric_key": metric_key,
            "period_end": period_end,
            "period_type": period_type,
            "dims_json": "{}",
            "value": value,
            "unit": unit,
            "currency": currency,
            "raw_label": "",
            "kind": "reported",
            "status": "admitted",
            "extractor": "test",
        },
    )
    store.commit()
    return fid


def _add_passage(
    store: KernelStore, ticker: str, text: str, *, period_end: str | None = None
) -> int:
    issuer_id = store.issuer_id(ticker)
    assert issuer_id is not None
    if not store.in_transaction:
        store.begin()
    doc_row: dict[str, Any] = {
        "issuer_id": issuer_id,
        "kind": "sec_earnings_filing",
        "source": "sec",
    }
    if period_end is not None:
        doc_row["period_end"] = period_end
        doc_row["filed_at"] = period_end
    doc_id = store.insert_one("documents", doc_row)
    pid = store.insert_one(
        "passages",
        {
            "document_id": doc_id,
            "kind": "table",
            "speaker": "",
            "locator_json": "{}",
            "text": text,
        },
    )
    store.commit()
    return pid


TWO_TABLE_RELEASE = """<html><body>
<p>Three Months Ended September 30, 2026 (in thousands)</p>
<table>
<tr><th></th><th>Three Months Ended September 30, 2026</th><th>Three Months Ended September 30, 2025</th></tr>
<tr><td>Total revenue</td><td>$ 900,000</td><td>$ 700,000</td></tr>
<tr><td>Operating income</td><td>$ 180,000</td><td>$ 120,000</td></tr>
</table>
<p>Balance Sheet (in thousands)</p>
<table>
<tr><th></th><th>As of September 30, 2026</th><th>As of December 31, 2025</th></tr>
<tr><td>Cash and cash equivalents</td><td>$ 450,000</td><td>$ 320,000</td></tr>
<tr><td>Total debt</td><td>$ 100,000</td><td>$ 110,000</td></tr>
</table>
</body></html>"""


OLD_RELEASE = """<html><body>
<p>Three Months Ended September 30, 2024 (in thousands)</p>
<table>
<tr><th></th><th>Three Months Ended September 30, 2024</th></tr>
<tr><td>Total revenue</td><td>$ 500,000</td></tr>
</table>
<p>Balance Sheet (in thousands)</p>
<table>
<tr><th></th><th>As of September 30, 2024</th></tr>
<tr><td>Cash and cash equivalents</td><td>$ 200,000</td></tr>
<tr><td>Total debt</td><td>$ 90,000</td></tr>
</table>
</body></html>"""


# --- Fix 1: Tight, per-table incremental re-extraction ---------------------------------------


def test_reread_release_metrics_filter_and_skips_segments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines: dict[str, list[release.Line]] = {
        "*": [],
        "ACME": [release.Line("fin:revenue", "currency", label=re.compile("^total revenue$"))],
        "ACME:prose": [],
    }
    monkeypatch.setattr(release, "_lines", lambda: lines)

    seg_calls = 0
    real_seg = segments.table_rows

    def _spy_seg(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        nonlocal seg_calls
        seg_calls += 1
        return real_seg(*args, **kwargs)

    monkeypatch.setattr(segments, "table_rows", _spy_seg)

    store = KernelStore.create(tmp_path / "k.db")
    try:
        store.begin()
        got = acquire.store_bytes(
            store,
            ticker="ACME",
            source="issuer",
            kind="sec_earnings_filing",
            url="https://example.com/ex99.htm",
            content=TWO_TABLE_RELEASE.encode(),
            period_end="2026-09-30",
        )
        assert got.document_id is not None
        assert extract.document(store, got.document_id).facts == 2
        seg_calls = 0

        lines["ACME"].extend(
            [
                release.Line(
                    "fin:cash_and_equivalents",
                    "currency",
                    label=re.compile("^cash and cash equivalents$"),
                    at_end=True,
                ),
                release.Line(
                    "fin:total_debt",
                    "currency",
                    label=re.compile("^total debt$"),
                    at_end=True,
                ),
            ]
        )

        # Empty metrics short-circuits cleanly
        assert extract.reread_release(store, got.document_id, metrics=()) == 0
        assert seg_calls == 0

        # Requesting only cash adds cash, omits total_debt, and skips segment extraction
        added = extract.reread_release(store, got.document_id, metrics=["fin:cash_and_equivalents"])
        assert added == 2
        assert seg_calls == 0
        assert (
            extract.reread_release(store, got.document_id, metrics=["fin:cash_and_equivalents"])
            == 0
        )
        store.commit()

        assert "fin:cash_and_equivalents" in store.document_metric_keys(got.document_id)
        assert "fin:total_debt" not in store.document_metric_keys(got.document_id)
        cash = calc.series(store, "ACME", "fin:cash_and_equivalents")
        assert cash[("2026-09-30", "Q3")].value == pytest.approx(450_000_000.0)
    finally:
        store.close()


def test_reread_release_per_table_stability_and_brand_new_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines: dict[str, list[release.Line]] = {
        "*": [],
        "ACME": [release.Line("fin:revenue", "currency", label=re.compile("^total revenue$"))],
        "ACME:prose": [],
    }
    monkeypatch.setattr(release, "_lines", lambda: lines)

    store = KernelStore.create(tmp_path / "k.db")
    try:
        store.begin()
        got = acquire.store_bytes(
            store,
            ticker="ACME",
            source="issuer",
            kind="sec_earnings_filing",
            url="https://example.com/ex99.htm",
            content=TWO_TABLE_RELEASE.encode(),
            period_end="2026-09-30",
        )
        assert got.document_id is not None
        assert extract.document(store, got.document_id).facts == 2
        table_passages = sorted(
            (p for p in store.passages(document_id=got.document_id) if p["kind"] == "table"),
            key=lambda p: int(json.loads(p["locator_json"])["table"]),
        )
        assert len(table_passages) == 2

        # Mutate table 0 (unrelated table shifts text), keep table 1 (balance sheet) intact
        store.conn.execute(
            "UPDATE passages SET text = 'mutated footnote' WHERE id = ?",
            (int(table_passages[0]["id"]),),
        )
        lines["ACME"].extend(
            [
                release.Line(
                    "fin:operating_income", "currency", label=re.compile("^operating income$")
                ),
                release.Line(
                    "fin:cash_and_equivalents",
                    "currency",
                    label=re.compile("^cash and cash equivalents$"),
                    at_end=True,
                ),
            ]
        )

        # Matched table 1 still emits cash; mutated table 0 does NOT emit operating_income
        added = extract.reread_release(store, got.document_id)
        assert added == 2
        have = store.document_metric_keys(got.document_id)
        assert "fin:cash_and_equivalents" in have
        assert "fin:operating_income" not in have
        assert extract.replaced_tables(store, got.document_id) == set()

        # Verify cash facts cite table 1's existing kept passage
        cash_rows = [
            r
            for r in store.admitted_facts(
                store.issuer_id("ACME") or 0, ["fin:cash_and_equivalents"]
            )
        ]
        assert {int(r["passage_id"]) for r in cash_rows} == {int(table_passages[1]["id"])}

        # Brand-new table (index 2 not in kept_tables) emits facts and inserts a passage
        # without replacing mutated table 0.
        real_parse = tables.parse
        extra_html = """<table>
        <tr><th></th><th>As of September 30, 2026</th></tr>
        <tr><td>Short-term investments</td><td>$ 75,000</td></tr>
        </table>"""
        extra_table = real_parse(extra_html, fye_month=12)[0]
        extra_table = tables.Table(
            index=2,
            source=extra_table.source,
            scale=1_000.0,
            currency="USD",
            context=extra_table.context,
            rows=extra_table.rows,
        )

        def _parse_with_extra(content: str, fye_month: int = 12) -> list[tables.Table]:
            return [*real_parse(content, fye_month=fye_month), extra_table]

        monkeypatch.setattr(tables, "parse", _parse_with_extra)
        lines["ACME"].append(
            release.Line(
                "fin:short_term_investments",
                "currency",
                label=re.compile("^short-term investments$"),
                at_end=True,
            )
        )
        added_new = extract.reread_release(store, got.document_id)
        assert added_new == 1
        assert extract.replaced_tables(store, got.document_id) == set()
        assert "fin:short_term_investments" in store.document_metric_keys(got.document_id)
        assert store.search_passages('"Short-term investments"')
        store.commit()
    finally:
        store.close()


def test_feeds_releases_cli_since_and_metric_filters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    lines: dict[str, list[release.Line]] = {
        "*": [],
        "ACME": [release.Line("fin:revenue", "currency", label=re.compile("^total revenue$"))],
        "ACME:prose": [],
    }
    monkeypatch.setattr(release, "_lines", lambda: lines)

    db = tmp_path / "k.db"
    store = KernelStore.create(db)
    store.begin()
    old_doc = acquire.store_bytes(
        store,
        ticker="ACME",
        source="issuer",
        kind="sec_earnings_filing",
        url="https://example.com/old.htm",
        content=OLD_RELEASE.encode(),
        period_end="2024-09-30",
    )
    new_doc = acquire.store_bytes(
        store,
        ticker="ACME",
        source="issuer",
        kind="sec_earnings_filing",
        url="https://example.com/new.htm",
        content=TWO_TABLE_RELEASE.encode(),
        period_end="2026-09-30",
    )
    assert old_doc.document_id is not None and new_doc.document_id is not None
    extract.document(store, old_doc.document_id)
    extract.document(store, new_doc.document_id)
    store.commit()
    store.close()

    lines["ACME"].extend(
        [
            release.Line(
                "fin:cash_and_equivalents",
                "currency",
                label=re.compile("^cash and cash equivalents$"),
                at_end=True,
            ),
            release.Line(
                "fin:total_debt",
                "currency",
                label=re.compile("^total debt$"),
                at_end=True,
            ),
        ]
    )

    rc = kernel_cli.main(
        [
            "feeds",
            "releases",
            "--db",
            str(db),
            "--ticker",
            "ACME",
            "--since",
            "2026-01-01",
            "--metric",
            "fin:cash_and_equivalents",
        ]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {"ACME": 2}

    with closing(KernelStore.open(db)) as check_store:
        assert "fin:cash_and_equivalents" not in check_store.document_metric_keys(
            old_doc.document_id
        )
        assert "fin:cash_and_equivalents" in check_store.document_metric_keys(new_doc.document_id)
        assert "fin:total_debt" not in check_store.document_metric_keys(new_doc.document_id)


# --- Fix 2: Recent-IPO DCF presentation view gate --------------------------------------------


def _grid_html(cols: list[tuple[str, bool]]) -> str:
    heads = ["<th>Line item</th>"] + [
        f"<th{' hidden' if not shown else ''}>{label}</th>" for label, shown in cols
    ]
    cells = ["<td>Revenue</td>"] + [
        f"<td{' hidden' if not shown else ''}>100</td>" for _, shown in cols
    ]
    return (
        "<table class='dcf-grid'>"
        f"<thead><tr>{''.join(heads)}</tr></thead>"
        f"<tbody><tr data-dcf-row='revenue'>{''.join(cells)}</tr></tbody>"
        "</table>"
    )


def _view_only(html: str) -> list[str]:
    return [f for f in dcf_view_check.faults(html, "", run_id=1, turns=()) if f.startswith("view:")]


def test_view_check_caps_required_fiscal_years_for_recent_ipos() -> None:
    fc4 = [("FY26E", True), ("FY27E", True), ("FY28E", True), ("FY29E", True), ("FY30E", False)]

    # Recent IPO with 0 annual 10-K FYs (e.g. SPCX) passes view check
    assert _view_only(_grid_html([("LTM", True), *fc4])) == []

    # 1 historical FY available: 1 shown passes, 0 shown fails
    assert _view_only(_grid_html([("FY25A", True), ("LTM", True), *fc4])) == []
    assert _view_only(_grid_html([("FY25A", False), ("LTM", True), *fc4])) == [
        "view: 0 fiscal years show by default, not 1"
    ]

    # >= 2 historical FYs available: exact == 2 requirement preserved
    assert (
        _view_only(
            _grid_html([("FY23A", False), ("FY24A", True), ("FY25A", True), ("LTM", True), *fc4])
        )
        == []
    )
    assert _view_only(
        _grid_html([("FY23A", False), ("FY24A", False), ("FY25A", True), ("LTM", True), *fc4])
    ) == ["view: 1 fiscal years show by default, not 2"]

    # Forecast years still strictly require non-zero forecast columns
    assert _view_only(_grid_html([("FY24A", True), ("FY25A", True), ("LTM", True)])) == [
        "view: 0 forecast years show by default, not 4"
    ]


# --- Fix 3: Diagnostics effective RONIC & Bear late-ROIC inversion ---------------------------


def test_diagnostics_effective_ronic_and_bear_late_roic_inversion(tmp_path: Path) -> None:
    heavy_bear: dict[str, Any] = {
        **SETS["META"],
        "ronic": 0.30,
        "base:ronic": 0.22,
        "bull:ronic": 0.30,
        "bear:capex:y1": 0.30,
        "bear:capex:y2": 0.30,
        "bear:capex:y5": 0.30,
        "bear:capex:y10": 0.30,
        "bear:seg_a_volume:y1": 0.02,
        "bear:seg_a_volume:y2": 0.02,
        "bear:seg_a_volume:y5": 0.01,
        "bear:seg_a_volume:y10": 0.01,
        "bear:seg_a_price:y1": 0.0,
        "bear:seg_a_price:y2": 0.0,
        "bear:seg_a_price:y5": 0.0,
        "bear:seg_a_price:y10": 0.0,
    }
    with closing(kit.store_for(tmp_path, "CAPX")) as store:
        row = kit.saved(store, "CAPX", "driver:capacity_capex", heavy_bear)
        detail = json.loads(row["detail_json"])
        wacc = float(detail["outputs"]["wacc"])

        diag, _ = dcf_diagnostics.compute(
            store, "CAPX", "driver:capacity_capex", row, heavy_bear, detail, None, ON
        )
        tc = diag["terminal_checks"]
        assert tc["ronic"] == pytest.approx(0.22)
        assert tc["ronic_effective"]["base"] == pytest.approx(0.22)
        assert tc["ronic_effective"]["bear"] == pytest.approx(round(wacc, 4))
        assert tc["ronic_effective"]["bull"] == pytest.approx(0.30)

        # Fallback when ronic_effective is absent (legacy runs): base:ronic -> ronic
        legacy = json.loads(row["detail_json"])
        legacy["outputs"].pop("ronic_effective", None)
        diag_leg, _ = dcf_diagnostics.compute(
            store, "CAPX", "driver:capacity_capex", row, heavy_bear, legacy, None, ON
        )
        assert diag_leg["terminal_checks"]["ronic"] == pytest.approx(0.22)
        assert "ronic_effective" not in diag_leg["terminal_checks"]

        no_base_in = {k: v for k, v in heavy_bear.items() if k != "base:ronic"}
        diag_fb, _ = dcf_diagnostics.compute(
            store, "CAPX", "driver:capacity_capex", row, no_base_in, legacy, None, ON
        )
        assert diag_fb["terminal_checks"]["ronic"] == pytest.approx(0.30)

        # bear_late_roic_inversion flag (> base + 0.005)
        for late_map, want in (
            ({"bear": 0.26, "base": 0.20, "bull": 0.30}, True),
            ({"bear": 0.2051, "base": 0.20, "bull": 0.30}, True),
            ({"bear": 0.205, "base": 0.20, "bull": 0.30}, False),
            ({"bear": 0.14, "base": 0.20, "bull": 0.30}, False),
            ({"bear": None, "base": 0.20, "bull": 0.30}, False),
        ):
            mod = json.loads(row["detail_json"])
            mod["outputs"]["late_capital_return"] = late_map
            d_inv, _ = dcf_diagnostics.compute(
                store, "CAPX", "driver:capacity_capex", row, heavy_bear, mod, None, ON
            )
            assert d_inv["terminal_checks"]["bear_late_roic_inversion"] is want


# --- Fix 4: Stale filing cash guard in K4 ----------------------------------------------------


def test_k4_stale_filing_cash_guard(tmp_path: Path) -> None:
    with closing(kit.store_for(tmp_path, "STLE", "CURR", "OTHR")) as store:
        # Stale FY24 cash (2024-12-31) vs Q3 2026 balance_date (2026-09-30): 638 days > 180
        stale_fid = _add_fact(
            store, "STLE", "fin:cash_and_equivalents", "2024-12-31", "FY", 1_000e6
        )
        fresh_fid = _add_fact(store, "STLE", "fin:total_assets", "2026-09-30", "Q3", 9_000e6)
        pid = _add_passage(
            store,
            "STLE",
            "Q3 2026 cash and marketable securities: $2,000 million.",
            period_end="2026-09-30",
        )
        other_pid = _add_passage(
            store,
            "OTHR",
            "Other issuer Q3 2026 cash: $2,000 million.",
            period_end="2026-09-30",
        )
        bal_q3_2026 = dt.date(2026, 9, 30).toordinal()

        # 1. Stale facts cash + verified newer [p:id] in assumption_pass.why["cash_m"] -> FLAG
        r_cited_p = kit.saved(
            store,
            "STLE",
            "driver:acv",
            synthetic.ACV | {"cash_m": 2_000.0, "balance_date": bal_q3_2026},
            source={
                "assumption_pass": {
                    "why": {"cash_m": f"Q3 2026 press release balance sheet [p:{pid}]."}
                }
            },
        )
        k4_p = _by_id(dcf_check.check_run(store, r_cited_p, on="2026-10-20"), "K4")
        assert k4_p and [f.severity for f in k4_p] == ["flag"]
        assert "stale" in k4_p[0].words.lower() and f"[p:{pid}]" in k4_p[0].words

        # 2. Stale facts cash + verified newer [f:id] in top-level why["cash_m"] -> FLAG
        r_cited_f = kit.saved(
            store,
            "STLE",
            "driver:acv",
            synthetic.ACV | {"cash_m": 2_000.0, "balance_date": bal_q3_2026},
            source={"why": {"cash_m": {"reason": f"Updated Q3 balance [f:{fresh_fid}]"}}},
        )
        k4_f = _by_id(dcf_check.check_run(store, r_cited_f, on="2026-10-20"), "K4")
        assert k4_f and [f.severity for f in k4_f] == ["flag"]

        # 2b. Negative bypass checks: fabricated [p:999999], cross-issuer [p:other_pid], or
        # citing the stale filing's own [f:stale_fid] must NOT downgrade -> ESCALATE
        for bad_cite in ("[p:999999]", f"[p:{other_pid}]", f"[f:{stale_fid}]"):
            r_bad = kit.saved(
                store,
                "STLE",
                "driver:acv",
                synthetic.ACV | {"cash_m": 2_000.0, "balance_date": bal_q3_2026},
                source={"why": {"cash_m": {"reason": f"Claimed cash {bad_cite}"}}},
            )
            k4_bad = _by_id(dcf_check.check_run(store, r_bad, on="2026-10-20"), "K4")
            assert any(f.severity == "escalate" for f in k4_bad), (
                f"Expected escalate for {bad_cite}, got {k4_bad}"
            )

        # 3. Stale facts cash WITHOUT primary cite in why["cash_m"] (even with seed from_facts
        # [f:id] or non-primary [s:1] in why) -> ESCALATE
        r_uncited = kit.saved(
            store,
            "STLE",
            "driver:acv",
            synthetic.ACV | {"cash_m": 2_000.0, "balance_date": bal_q3_2026},
            source={
                "from_facts": {"cash_m": f"[f:{stale_fid}]"},
                "assumption_pass": {"why": {"cash_m": "Estimated higher cash [s:1]."}},
            },
        )
        k4_u = _by_id(dcf_check.check_run(store, r_uncited, on="2026-10-20"), "K4")
        assert any(f.severity == "escalate" for f in k4_u)

        # 4. Current filing cash (<= 180 days: 2026-06-30 vs 2026-09-30 = 92 days) WITH [p:id] -> ESCALATE
        _add_fact(store, "CURR", "fin:cash_and_equivalents", "2026-06-30", "Q2", 1_000e6)
        curr_pid = _add_passage(
            store, "CURR", "Balance sheet cash: $2,000 million.", period_end="2026-09-30"
        )
        r_curr = kit.saved(
            store,
            "CURR",
            "driver:acv",
            synthetic.ACV | {"cash_m": 2_000.0, "balance_date": bal_q3_2026},
            source={"assumption_pass": {"why": {"cash_m": f"Higher cash per [p:{curr_pid}]."}}},
        )
        k4_c = _by_id(dcf_check.check_run(store, r_curr, on="2026-10-20"), "K4")
        assert any(f.severity == "escalate" for f in k4_c)

        # 5. Exact 180-day boundary is still considered current -> ESCALATE
        bal_exact_180 = dt.date(2024, 12, 31) + dt.timedelta(days=180)
        r_180 = kit.saved(
            store,
            "STLE",
            "driver:acv",
            synthetic.ACV
            | {
                "cash_m": 2_000.0,
                "balance_date": bal_exact_180.toordinal(),
                "valuation_date": dt.date(2025, 7, 1).toordinal(),
                "fiscal_year_end": dt.date(2025, 12, 31).toordinal(),
            },
            on="2025-07-01",
            source={"assumption_pass": {"why": {"cash_m": f"Cited [p:{pid}]."}}},
        )
        k4_180 = _by_id(dcf_check.check_run(store, r_180, on="2025-07-01"), "K4")
        assert any(f.severity == "escalate" for f in k4_180)

        # 6. Falls back to as_of when balance_date is absent (fcff has no balance_date input)
        r_fcff_stale = kit.saved(
            store,
            "STLE",
            "fcff",
            synthetic.FCFF | {"cash_m": 2_000.0},
            on="2026-10-20",
            source={"assumption_pass": {"why": {"cash_m": f"Updated cash [p:{pid}]."}}},
        )
        k4_fcff = _by_id(dcf_check.check_run(store, r_fcff_stale, on="2026-10-20"), "K4")
        assert k4_fcff and [f.severity for f in k4_fcff] == ["flag"]
