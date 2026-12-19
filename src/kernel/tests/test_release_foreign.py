"""Foreign-issuer release derivation fixes and LVMUY/NTDOY/1548.HK config tests (offline)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kernel import calc, extract, facts, issuers, release, segments, tables
from kernel.store import KernelStore
from kernel.tables import Cell, Table


def _cell(
    label: str,
    header: str,
    value: float,
    *,
    row: int = 1,
    col: int = 1,
    section: str = "",
    percent: bool = False,
    scale: float = 1e6,
    months: int | None = 6,
    period_end: str | None = "2025-06-30",
    instant: bool = False,
    change: bool = False,
) -> Cell:
    raw = f"{value:g}%" if percent else f"{value:,.0f}"
    return Cell(
        row=row,
        col=col,
        label=label,
        section=section,
        header=header,
        raw=raw,
        value=value,
        percent=percent,
        scale=1.0 if percent else scale,
        months=months,
        period_end=period_end,
        instant=instant,
        change=change,
    )


def test_derive_quarters_skips_percent_rows_and_keeps_currency_flows(tmp_path: Path) -> None:
    """YTD subtraction (6M-Q1, 9M-6M, FY-9M) derives standalone currency quarters while never
    subtracting percentage growth rows."""
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    issuer = store.ensure_issuer("LVMUY")
    store.ensure_metrics(
        [
            {"key": "fin:revenue", "family": "financial", "label": "revenue"},
            {
                "key": "kpi:LVMUY:flg_organic_growth",
                "issuer_id": issuer,
                "family": "kpi",
                "label": "Fashion & Leather Goods organic revenue growth",
                "unit": "percent",
            },
        ]
    )
    rev_base = {
        "issuer_id": issuer,
        "metric_key": "fin:revenue",
        "kind": "reported",
        "unit": "EUR",
        "currency": "EUR",
        "extractor": release.EXTRACTOR,
        "status": "admitted",
        "raw_value_text": "x",
        "captured_at": "2026-01-30",
    }
    pct_base = {
        "issuer_id": issuer,
        "metric_key": "kpi:LVMUY:flg_organic_growth",
        "kind": "reported",
        "unit": "percent",
        "currency": None,
        "extractor": release.EXTRACTOR,
        "status": "admitted",
        "raw_value_text": "x%",
        "captured_at": "2026-01-30",
    }
    store.insert_rows(
        "facts",
        [
            {**rev_base, "period_end": "2025-03-31", "period_type": "Q1", "value": 20_311e6},
            {**rev_base, "period_end": "2025-06-30", "period_type": "6M", "value": 39_810e6},
            {**rev_base, "period_end": "2025-09-30", "period_type": "9M", "value": 58_090e6},
            {**rev_base, "period_end": "2025-12-31", "period_type": "FY", "value": 80_807e6},
            {**pct_base, "period_end": "2025-03-31", "period_type": "Q1", "value": -5.0},
            {**pct_base, "period_end": "2025-06-30", "period_type": "6M", "value": -7.0},
            {**pct_base, "period_end": "2025-09-30", "period_type": "9M", "value": -6.0},
            {**pct_base, "period_end": "2025-12-31", "period_type": "FY", "value": -5.0},
        ],
    )
    assert release.derive_quarters(store, issuer, 12) == 3
    assert release.derive_quarters(store, issuer, 12) == 0
    store.commit()

    rev = facts.get(store, "LVMUY", ["fin:revenue"])
    q2 = rev.one("fin:revenue", "2025-06-30", "Q2")
    q3 = rev.one("fin:revenue", "2025-09-30", "Q3")
    q4 = rev.one("fin:revenue", "2025-12-31", "Q4")
    assert q2 is not None and q2.value == pytest.approx(19_499e6) and q2.kind == "derived"
    assert q3 is not None and q3.value == pytest.approx(18_280e6) and q3.kind == "derived"
    assert q4 is not None and q4.value == pytest.approx(22_717e6) and q4.kind == "derived"

    pct = facts.get(store, "LVMUY", ["kpi:LVMUY:flg_organic_growth"])
    assert pct.one("kpi:LVMUY:flg_organic_growth", "2025-06-30", "Q2") is None
    assert pct.one("kpi:LVMUY:flg_organic_growth", "2025-09-30", "Q3") is None
    assert pct.one("kpi:LVMUY:flg_organic_growth", "2025-12-31", "Q4") is None
    assert {(f.period_end, f.period_type, f.kind) for f in pct.facts} == {
        ("2025-03-31", "Q1", "reported"),
        ("2025-06-30", "6M", "reported"),
        ("2025-09-30", "9M", "reported"),
        ("2025-12-31", "FY", "reported"),
    }
    store.close()


@pytest.mark.parametrize(
    ("spans_and_ends", "expected"),
    [
        ([(6, "2024-06-30"), (6, "2025-06-30")], [("2025-06-30", "6M")]),
        ([(12, "2024-12-31"), (12, "2025-12-31")], [("2025-12-31", "FY")]),
        ([(9, "2024-09-30"), (9, "2025-09-30")], [("2025-09-30", "9M")]),
        ([(3, "2024-03-31"), (3, "2025-03-31")], [("2025-03-31", "Q1")]),
        (
            [(3, "2025-09-30"), (3, "2024-09-30"), (9, "2025-09-30"), (9, "2024-09-30")],
            [("2025-09-30", "Q3")],
        ),
        ([(6, "2025-06-30"), (12, "2025-12-31")], []),
        ([], []),
    ],
)
def test_cell_period_inherits_sole_span_for_periodless_change_columns(
    spans_and_ends: list[tuple[int, str]],
    expected: list[tuple[str, str]],
) -> None:
    row = [
        _cell("Total LVMH", f"Col {i}", 100.0 + i, col=i + 1, months=m, period_end=end)
        for i, (m, end) in enumerate(spans_and_ends)
    ]
    row.append(
        _cell(
            "Total LVMH",
            "Organic*",
            -3.0,
            col=len(row) + 1,
            percent=True,
            months=None,
            period_end=None,
            change=True,
        )
    )
    table = Table(
        index=0,
        source="html",
        scale=1e6,
        currency=None,
        context="Revenue by business group changed as follows:",
        rows=[("Total LVMH", "", row)],
    )
    facts_out = release.facts_from_tables(
        [table],
        [1],
        ticker="LVMUY",
        issuer_id=104,
        document_id=1,
        captured_at="2025-07-25T00:00:00+00:00",
        fye_month=12,
    )
    organic = [
        (str(r["period_end"]), str(r["period_type"]))
        for r in facts_out
        if r["metric_key"] == "kpi:LVMUY:organic_revenue_growth"
    ]
    assert organic == expected


def test_lvmuy_release_lines_cover_all_22_table_metrics_and_q4_prose() -> None:
    """Every LVMUY table rule (consolidated + 5 business groups) and Q4 prose pattern extracts
    with EUR currency, proper IFRS/APM/organic bases, at_end stock dates, and Reported excluded."""
    highlights_h1 = Table(
        index=0,
        source="html",
        scale=1e6,
        currency=None,
        context="LVMH First-half 2025 results Financial highlights",
        rows=[
            (
                "Revenue",
                "",
                [
                    _cell(
                        "Revenue", "First-half 2024", 41_677, row=1, col=1, period_end="2024-06-30"
                    ),
                    _cell(
                        "Revenue", "First-half 2025", 39_810, row=1, col=2, period_end="2025-06-30"
                    ),
                ],
            ),
            (
                "Profit from recurring operations",
                "",
                [
                    _cell(
                        "Profit from recurring operations",
                        "First-half 2025",
                        9_012,
                        row=2,
                        col=2,
                        period_end="2025-06-30",
                    ),
                ],
            ),
            (
                "Net profit, Group share",
                "",
                [
                    _cell(
                        "Net profit, Group share",
                        "First-half 2025",
                        5_698,
                        row=3,
                        col=2,
                        period_end="2025-06-30",
                    ),
                ],
            ),
            (
                "Operating free cash flow",
                "",
                [
                    _cell(
                        "Operating free cash flow",
                        "First-half 2025",
                        4_037,
                        row=4,
                        col=2,
                        period_end="2025-06-30",
                    ),
                ],
            ),
            (
                "Net financial debt",
                "",
                [
                    _cell(
                        "Net financial debt",
                        "First-half 2025",
                        10_211,
                        row=5,
                        col=2,
                        period_end="2025-06-30",
                    ),
                ],
            ),
            (
                "Equity",
                "",
                [
                    _cell(
                        "Equity", "First-half 2025", 66_400, row=6, col=2, period_end="2025-06-30"
                    ),
                ],
            ),
        ],
    )
    highlights_fy = Table(
        index=1,
        source="html",
        scale=1e6,
        currency=None,
        context="LVMH Full-year 2025 results Financial highlights",
        rows=[
            (
                "Net profit (Group share)",
                "",
                [
                    _cell(
                        "Net profit (Group share)",
                        "2025",
                        10_878,
                        row=1,
                        col=2,
                        months=12,
                        period_end="2025-12-31",
                    ),
                ],
            ),
        ],
    )
    groups = [
        ("Wines & Spirits", 2_588, -8.0, -7.0, 524),
        ("Fashion & Leather Goods", 19_115, -8.0, -7.0, 6_636),
        ("Perfumes & Cosmetics", 4_082, -1.0, 0.0, 425),
        ("Watches & Jewelry", 5_090, -1.0, 0.0, 762),
        ("Selective Retailing", 8_620, 0.0, 2.0, 876),
    ]
    rev_rows: list[tuple[str, str, list[Cell]]] = []
    for idx, (name, rev_val, rep_pct, org_pct, _) in enumerate(groups, start=1):
        rev_rows.append(
            (
                name,
                "",
                [
                    _cell(
                        name,
                        "First-half 2024",
                        rev_val + 100,
                        row=idx,
                        col=1,
                        period_end="2024-06-30",
                    ),
                    _cell(
                        name, "First-half 2025", rev_val, row=idx, col=2, period_end="2025-06-30"
                    ),
                    _cell(
                        name,
                        "Reported",
                        rep_pct,
                        row=idx,
                        col=3,
                        percent=True,
                        months=None,
                        period_end=None,
                        change=True,
                    ),
                    _cell(
                        name,
                        "Organic*",
                        org_pct,
                        row=idx,
                        col=4,
                        percent=True,
                        months=None,
                        period_end=None,
                        change=True,
                    ),
                ],
            )
        )
    rev_rows.append(
        (
            "Total LVMH",
            "",
            [
                _cell(
                    "Total LVMH", "First-half 2024", 41_677, row=6, col=1, period_end="2024-06-30"
                ),
                _cell(
                    "Total LVMH", "First-half 2025", 39_810, row=6, col=2, period_end="2025-06-30"
                ),
                _cell(
                    "Total LVMH",
                    "Reported",
                    -4.0,
                    row=6,
                    col=3,
                    percent=True,
                    months=None,
                    period_end=None,
                    change=True,
                ),
                _cell(
                    "Total LVMH",
                    "Organic*",
                    -3.0,
                    row=6,
                    col=4,
                    percent=True,
                    months=None,
                    period_end=None,
                    change=True,
                ),
            ],
        )
    )
    rev_by_bg = Table(
        index=2,
        source="html",
        scale=1e6,
        currency=None,
        context="Revenue by business group changed as follows:",
        rows=rev_rows,
    )
    opinc_by_bg = Table(
        index=3,
        source="html",
        scale=1e6,
        currency=None,
        context="Profit from recurring operations by business group changed as follows:",
        rows=[
            (
                name,
                "",
                [
                    _cell(
                        name, "First-half 2025", opinc_val, row=idx, col=2, period_end="2025-06-30"
                    ),
                ],
            )
            for idx, (name, _, _, _, opinc_val) in enumerate(groups, start=1)
        ],
    )

    tables_list = [highlights_h1, highlights_fy, rev_by_bg, opinc_by_bg]
    rows = release.facts_from_tables(
        tables_list,
        [10, 11, 12, 13],
        ticker="LVMUY",
        issuer_id=104,
        document_id=6883,
        captured_at="2025-07-25T00:00:00+00:00",
        fye_month=12,
    )
    got = {(r["metric_key"], r["period_end"], r["period_type"]): r for r in rows}

    # All 22 metrics configured for LVMUY must be matched
    own_lines = [line.metric for line, generic in release.lines_for("LVMUY")[0] if not generic]
    assert len(own_lines) == 22
    assert set(own_lines).issubset({r["metric_key"] for r in rows})

    # Consolidated highlights + balance sheet at_end stocks
    assert got[("fin:revenue", "2025-06-30", "6M")]["value"] == pytest.approx(39_810e6)
    assert got[("fin:revenue", "2025-06-30", "6M")]["currency"] == "EUR"
    assert got[("fin:operating_income", "2025-06-30", "6M")]["basis"] == "IFRS recurring"
    assert got[("fin:net_income", "2025-06-30", "6M")]["value"] == pytest.approx(5_698e6)
    assert got[("fin:net_income", "2025-12-31", "FY")]["value"] == pytest.approx(10_878e6)
    assert got[("kpi:LVMUY:operating_free_cash_flow", "2025-06-30", "6M")]["basis"] == "IFRS APM"
    assert got[("fin:total_stockholders_equity", "2025-06-30", "Q2")]["value"] == pytest.approx(
        66_400e6
    )
    assert got[("kpi:LVMUY:net_financial_debt", "2025-06-30", "Q2")]["value"] == pytest.approx(
        10_211e6
    )

    # Periodless Organic* change column inherits 6M span and ignores Reported (-4% vs -3%, -8% vs -7%)
    assert got[("kpi:LVMUY:organic_revenue_growth", "2025-06-30", "6M")]["value"] == pytest.approx(
        -3.0
    )
    assert got[("kpi:LVMUY:flg_organic_growth", "2025-06-30", "6M")]["value"] == pytest.approx(-7.0)
    assert got[("kpi:LVMUY:selective_retailing_organic_growth", "2025-06-30", "6M")][
        "value"
    ] == pytest.approx(2.0)
    assert got[("kpi:LVMUY:flg_operating_income", "2025-06-30", "6M")]["value"] == pytest.approx(
        6_636e6
    )
    assert (
        got[("kpi:LVMUY:wines_spirits_operating_income", "2025-06-30", "6M")]["basis"]
        == "IFRS recurring"
    )

    # Q4 prose extraction
    prose_rows = release.facts_from_prose(
        [(101, "In the fourth quarter, organic revenue growth came to 1%.")],
        ticker="LVMUY",
        issuer_id=104,
        document_id=6881,
        captured_at="2026-01-28T00:00:00+00:00",
        period_end="2025-12-31",
        fye_month=12,
    )
    assert len(prose_rows) == 1
    assert prose_rows[0]["metric_key"] == "kpi:LVMUY:organic_revenue_growth"
    assert (prose_rows[0]["period_end"], prose_rows[0]["period_type"]) == ("2025-12-31", "Q4")
    assert prose_rows[0]["value"] == pytest.approx(1.0)
    assert prose_rows[0]["unit"] == "percent" and prose_rows[0]["basis"] == "organic"

    neg_prose = release.facts_from_prose(
        [(102, "In the fourth quarter, organic revenue growth came to -2.5%.")],
        ticker="LVMUY",
        issuer_id=104,
        document_id=6881,
        captured_at="2026-01-28T00:00:00+00:00",
        period_end="2025-12-31",
        fye_month=12,
    )
    assert len(neg_prose) == 1 and neg_prose[0]["value"] == pytest.approx(-2.5)
    assert (
        release.facts_from_prose(
            [(103, "In the first quarter, organic revenue growth came to 3%.")],
            ticker="LVMUY",
            issuer_id=104,
            document_id=6884,
            captured_at="2025-04-15T00:00:00+00:00",
            period_end="2025-03-31",
            fye_month=12,
        )
        == []
    )

    # Segment tables config for LVMUY matches all 5 BGs and skips Total LVMH
    seg_rows = segments.table_rows(
        [rev_by_bg, opinc_by_bg],
        [12, 13],
        ticker="LVMUY",
        issuer_id=104,
        document_id=6883,
        captured_at="2025-07-25T00:00:00+00:00",
        fye_month=12,
    )
    rev_members = {
        json.loads(r["dims_json"])["segment"]
        for r in seg_rows
        if r["metric_key"] == segments.REVENUE and r["period_end"] == "2025-06-30"
    }
    op_members = {
        json.loads(r["dims_json"])["segment"]
        for r in seg_rows
        if r["metric_key"] == segments.OPERATING and r["period_end"] == "2025-06-30"
    }
    expected_members = {name for name, *_ in groups}
    assert rev_members == expected_members
    assert op_members == expected_members
    assert {r["currency"] for r in seg_rows} == {"EUR"}


@pytest.mark.parametrize(
    ("ticker", "label", "fye_month", "months", "period_end", "expected_period_type"),
    [
        ("NTDOY", "Profit attributable to owners of parent", 3, 6, "2026-09-30", "6M"),
        ("NTDOY", "Profit attributable to owners of the parent", 3, 12, "2026-03-31", "FY"),
        ("1548.HK", "Profit for the period", 12, 6, "2026-06-30", "6M"),
        ("1548.HK", "Profit for the year", 12, 12, "2025-12-31", "FY"),
        ("1548.HK", "Loss for the period", 12, 6, "2025-06-30", "6M"),
        ("1548.HK", "Loss for the year", 12, 12, "2024-12-31", "FY"),
        ("1548.HK", "Profit/(loss) for the period", 12, 6, "2026-06-30", "6M"),
        ("1548.HK", "Profit / (loss) for the year", 12, 12, "2025-12-31", "FY"),
        ("1548.HK", "(Loss)/profit for the year", 12, 12, "2025-12-31", "FY"),
        ("1548.HK", "Loss/profit for the period", 12, 6, "2026-06-30", "6M"),
        ("1548.HK", "Profit (loss) for the period", 12, 6, "2026-06-30", "6M"),
    ],
)
def test_generic_net_income_matches_jgaap_and_hkex_labels(
    ticker: str,
    label: str,
    fye_month: int,
    months: int,
    period_end: str,
    expected_period_type: str,
) -> None:
    table = Table(
        index=0,
        source="text",
        scale=1e6,
        currency=None,
        context="Consolidated Statements of Income",
        rows=[
            (
                label,
                "",
                [_cell(label, "Period", 1234.0, months=months, period_end=period_end)],
            )
        ],
    )
    rows = release.facts_from_tables(
        [table],
        [1],
        ticker=ticker,
        issuer_id=1,
        document_id=1,
        captured_at="2026-11-05T00:00:00+00:00",
        fye_month=fye_month,
    )
    assert len(rows) == 1
    assert rows[0]["metric_key"] == "fin:net_income"
    assert (rows[0]["period_end"], rows[0]["period_type"]) == (period_end, expected_period_type)
    assert rows[0]["value"] == pytest.approx(1_234e6)
    assert rows[0]["currency"] == issuers.currency(ticker)


@pytest.mark.parametrize(
    "label",
    [
        "Profit",
        "Profit before tax",
        "Profit attributable to non-controlling interests",
        "Profit for the period from continuing operations",
        "Loss for the year from discontinued operations",
        "Total comprehensive income for the year",
        "Other comprehensive loss for the period",
    ],
)
def test_generic_net_income_rejects_subtotals_and_non_net_income_labels(label: str) -> None:
    table = Table(
        index=0,
        source="text",
        scale=1e6,
        currency="USD",
        context="Consolidated Statements of Income",
        rows=[(label, "", [_cell(label, "Six months", 500.0, months=6, period_end="2026-06-30")])],
    )
    rows = release.facts_from_tables(
        [table],
        [1],
        ticker="1548.HK",
        issuer_id=41,
        document_id=1,
        captured_at="2026-08-17T00:00:00+00:00",
        fye_month=12,
    )
    assert rows == []


@pytest.mark.parametrize(
    "label",
    [
        "Net cash flows generated from operating activities",
        "Net cash flows generated from/(used in) operating activities",
        "Net cash flows from/(used in) operating activities",
        "Net cash flows (used in)/from operating activities",
        "Net cash flows (used in)/generated from operating activities",
        "Net cash flow generated from operating activities",
    ],
)
def test_generic_ocf_matches_ifrs_and_hkex_labels(label: str) -> None:
    table = Table(
        index=0,
        source="text",
        scale=1e3,
        currency="USD",
        context="Condensed Consolidated Statement of Cash Flows",
        rows=[
            (
                label,
                "",
                [
                    _cell(
                        label, "Six months", 42_500.0, scale=1e3, months=6, period_end="2026-06-30"
                    )
                ],
            )
        ],
    )
    rows = release.facts_from_tables(
        [table],
        [1],
        ticker="1548.HK",
        issuer_id=41,
        document_id=1,
        captured_at="2026-08-17T00:00:00+00:00",
        fye_month=12,
    )
    assert len(rows) == 1
    assert rows[0]["metric_key"] == "fin:net_cash_from_operating"
    assert (rows[0]["period_end"], rows[0]["period_type"]) == ("2026-06-30", "6M")
    assert rows[0]["value"] == pytest.approx(42_500_000.0)
    assert rows[0]["currency"] == "USD"


def test_issuers_config_for_1548hk_lvmuy_and_ntdoy() -> None:
    hk = issuers.profile("1548.HK")
    assert hk["currency"] == "USD"
    assert hk["fiscal_year_end"] == "1231"
    assert issuers.results_pages("1548.HK") == []

    lvmuy = issuers.profile("LVMUY")
    assert lvmuy["currency"] == "EUR"
    assert lvmuy["fiscal_year_end"] == "1231"
    assert [p["quarter"] for p in issuers.results_pages("LVMUY")] == ["1", "2", "3", "4"]
    assert issuers.segment_tables("LVMUY") == [
        {
            "axis": "segment",
            "section": "revenue by business group changed as follows",
            "skip": "^total lvmh$",
            "basis": "IFRS",
        },
        {
            "axis": "segment",
            "metric": "operating_income",
            "section": "profit from recurring operations by business group changed as follows",
            "skip": "^total lvmh$",
            "basis": "IFRS recurring",
        },
    ]

    ntdoy = issuers.profile("NTDOY")
    assert ntdoy["currency"] == "JPY"
    assert ntdoy["fiscal_year_end"] == "0331"
    assert [p["quarter"] for p in issuers.results_pages("NTDOY")] == ["1", "2", "3", "4"]


def test_chf_html_table_scale_currency_and_issuer_fallback() -> None:
    html = """
    <html><body>
    <p>Consolidated Statements of Income (in CHF millions)</p>
    <table>
      <tr><th></th><th>Three Months Ended March 31, 2026</th><th>Three Months Ended March 31, 2025</th></tr>
      <tr><td>Net sales</td><td>831.9</td><td>726.6</td></tr>
    </table>
    </body></html>
    """
    parsed = tables.parse(html)
    assert len(parsed) == 1
    assert parsed[0].currency == "CHF" and parsed[0].scale == 1e6
    rows = release.facts_from_tables(
        parsed,
        [1],
        ticker="ONON",
        issuer_id=1,
        document_id=1,
        captured_at="2026-05-12T00:00:00+00:00",
        fye_month=12,
    )
    assert len(rows) == 2 and {r["currency"] for r in rows} == {"CHF"}
    assert issuers.currency("ONON") == "CHF" and issuers.currency("BIRK") == "EUR"


def test_companyfacts_prefers_reporting_currency_over_usd_convenience_and_skips_usn() -> None:
    payload = {
        "facts": {
            "ifrs-full": {
                "Revenue": {
                    "units": {
                        "CHF": [
                            {
                                "start": "2023-01-01",
                                "end": "2023-12-31",
                                "val": 1792.1e6,
                                "form": "20-F",
                                "fp": "FY",
                                "filed": "2024-03-12",
                                "accn": "001",
                            },
                            {
                                "start": "2024-01-01",
                                "end": "2024-12-31",
                                "val": 2318.3e6,
                                "form": "20-F",
                                "fp": "FY",
                                "filed": "2025-03-04",
                                "accn": "002",
                            },
                        ],
                        "USD": [
                            {
                                "start": "2024-01-01",
                                "end": "2024-12-31",
                                "val": 2600.0e6,
                                "form": "20-F",
                                "fp": "FY",
                                "filed": "2025-03-04",
                                "accn": "002",
                            },
                        ],
                    }
                },
                "CashAndCashEquivalents": {
                    "units": {
                        "CHF": [
                            {
                                "end": "2024-12-31",
                                "val": 924.3e6,
                                "form": "20-F",
                                "fp": "FY",
                                "filed": "2025-03-04",
                                "accn": "002",
                            },
                        ],
                        "USD": [
                            {
                                "end": "2024-12-31",
                                "val": 629.3e6,
                                "form": "20-F",
                                "fp": "FY",
                                "filed": "2025-03-04",
                                "accn": "002",
                            },
                        ],
                        "USN": [
                            {
                                "end": "2024-12-31",
                                "val": 629.3e6,
                                "form": "20-F",
                                "fp": "FY",
                                "filed": "2025-03-04",
                                "accn": "002",
                            },
                        ],
                    }
                },
            }
        }
    }
    rows = extract.companyfacts_rows(
        payload, issuer_id=1, document_id=1, captured_at="2026-01-01T00:00:00+00:00"
    )
    assert all(r["unit"] != "USN" for r in rows)
    rev_2024 = [
        r for r in rows if r["metric_key"] == "fin:revenue" and r["period_end"] == "2024-12-31"
    ]
    admitted_rev = [r for r in rev_2024 if r["status"] == "admitted"]
    superseded_rev = [r for r in rev_2024 if r["status"] == "superseded"]
    assert len(admitted_rev) == 1 and admitted_rev[0]["currency"] == "CHF"
    assert len(superseded_rev) == 1 and superseded_rev[0]["reason_code"] == "non_reporting_currency"
    cash_2024 = [
        r
        for r in rows
        if r["metric_key"] == "fin:cash_and_equivalents" and r["status"] == "admitted"
    ]
    assert len(cash_2024) == 1 and cash_2024[0]["currency"] == "CHF"


def test_cross_currency_agreement_conflict_and_calc_refusal(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "ccy.db")
    store.begin()
    iid = store.ensure_issuer("ONON")
    store.insert_rows(
        "documents",
        [
            {
                "id": 1,
                "issuer_id": iid,
                "kind": "sec_companyfacts_snapshot",
                "source": "sec_xbrl",
                "filed_at": "2025-08-12",
            },
            {
                "id": 2,
                "issuer_id": iid,
                "kind": "sec_earnings_filing",
                "source": "sec_edgar",
                "filed_at": "2026-08-12",
            },
        ],
    )
    store.ensure_metrics([{"key": "fin:revenue", "family": "financial", "label": "revenue"}])
    base = {
        "issuer_id": iid,
        "metric_key": "fin:revenue",
        "dims_json": "{}",
        "kind": "reported",
        "status": "admitted",
    }
    store.insert_rows(
        "facts",
        [
            {
                **base,
                "period_end": "2025-06-30",
                "period_type": "Q2",
                "value": 749.2e6,
                "unit": "CHF",
                "currency": "CHF",
                "document_id": 1,
            },
            {
                **base,
                "period_end": "2025-06-30",
                "period_type": "Q2",
                "value": 749.2e6,
                "unit": "USD",
                "currency": "USD",
                "document_id": 2,
            },
            {
                **base,
                "period_end": "2026-06-30",
                "period_type": "Q2",
                "value": 850.0e6,
                "unit": "CHF",
                "currency": "CHF",
                "document_id": 1,
            },
        ],
    )
    store.commit()
    got = facts.get(store, "ONON", ["fin:revenue"])
    q2_25 = got.one("fin:revenue", "2025-06-30", "Q2")
    assert q2_25 is not None and q2_25.agreement == "conflict"
    # Q2 2026 resolved in CHF while Q2 2025 resolved in USD -> calc must refuse cross-currency YoY.
    yoy = calc.derive(store, "ONON", "revenue_yoy@1", "2026-06-30", "Q2")
    assert isinstance(yoy, calc.Failure) and yoy.reason == "mixed_or_unknown_currency"
    store.close()
