"""Table-header period inheritance, HTML structure edge cases, and European formats (pure)."""

from __future__ import annotations

import pytest

from kernel import release, tables


def test_bn_partial_headers_inherit_month_day_from_header_col0_and_paren_scale() -> None:
    """BN interim report puts 'FOR THE PERIODS ENDED SEP. 30' in column 0, duration + year in
    column headers, and '(MILLIONS, EXCEPT PER SHARE AMOUNTS)' as a parenthetical scale."""
    html = """<html><body><table>
    <tr>
      <td>FOR THE PERIODS ENDED SEP. 30</td>
      <td colspan="2">Three Months Ended</td>
      <td colspan="2">Nine Months Ended</td>
    </tr>
    <tr>
      <td></td><td>2026</td><td>2025</td><td>2026</td><td>2025</td>
    </tr>
    <tr><td colspan="5">TOTAL (MILLIONS, EXCEPT PER SHARE AMOUNTS)</td></tr>
    <tr><td>Revenues</td><td>20,691</td><td>18,917</td><td>58,677</td><td>54,944</td></tr>
    <tr><td>Net income</td><td>1,914</td><td>284</td><td>3,659</td><td>1,554</td></tr>
    </table></body></html>"""
    (table,) = tables.parse(html, fye_month=12)
    assert table.scale == 1e6
    rev = [(c.months, c.period_end, c.value, c.scale) for c in table.cells if c.label == "Revenues"]
    assert rev == [
        (3, "2026-09-30", 20691.0, 1e6),
        (3, "2025-09-30", 18917.0, 1e6),
        (9, "2026-09-30", 58677.0, 1e6),
        (9, "2025-09-30", 54944.0, 1e6),
    ]
    rows = release.facts_from_tables(
        [table],
        [1],
        ticker="BN",
        issuer_id=1,
        document_id=1,
        captured_at="2026-11-15T00:00:00+00:00",
        fye_month=12,
    )
    got = {(r["metric_key"], r["period_end"], r["period_type"]): r["value"] for r in rows}
    assert got[("fin:revenue", "2026-09-30", "Q3")] == 20_691_000_000.0
    assert got[("fin:revenue", "2025-09-30", "Q3")] == 18_917_000_000.0
    assert got[("fin:revenue", "2026-09-30", "9M")] == 58_677_000_000.0
    assert got[("fin:net_income", "2026-09-30", "Q3")] == 1_914_000_000.0


def test_bn_rowspan_headers_superscript_years_and_change_columns() -> None:
    """Rowspan on label/Note columns keeps year headers aligned; superscript footnotes on years
    (2025<sup>3</sup>) do not turn into data rows; 'Change' columns stay flagged as change."""
    html = """<html><body><p>Consolidated Statements of Operations</p><table>
    <tr>
      <td rowspan="2">FOR THE PERIODS ENDED SEP. 30 (MILLIONS)</td>
      <td rowspan="2">Note</td>
      <td colspan="3">Three Months Ended</td>
      <td colspan="3">Nine Months Ended</td>
    </tr>
    <tr>
      <td>2026</td><td>2025<sup>3</sup></td><td>Change</td>
      <td>2026</td><td>2025<sup>3</sup></td><td>Change</td>
    </tr>
    <tr>
      <td>Revenues</td><td>13</td>
      <td>20,691</td><td>18,917</td><td>1,774</td>
      <td>58,677</td><td>54,944</td><td>3,733</td>
    </tr>
    </table></body></html>"""
    (table,) = tables.parse(html, fye_month=12)
    assert len(table.rows) == 1  # year row with 2025^3 did not become a data row
    rev = table.rows[0][2]
    assert [(c.header, c.months, c.period_end, c.change, c.value) for c in rev] == [
        ("Note", None, None, False, 13.0),
        ("Three Months Ended 2026", 3, "2026-09-30", False, 20691.0),
        ("Three Months Ended 2025", 3, "2025-09-30", False, 18917.0),
        ("Three Months Ended Change", None, None, True, 1774.0),
        ("Nine Months Ended 2026", 9, "2026-09-30", False, 58677.0),
        ("Nine Months Ended 2025", 9, "2025-09-30", False, 54944.0),
        ("Nine Months Ended Change", None, None, True, 3733.0),
    ]


def test_fnv_zero_width_spacer_rows_preserve_multi_row_headers_and_balance_sheet_dates() -> None:
    """Toppan Merrill HTML inserts zero-width space (\\u200b) spacer rows between header rows;
    these must neither pollute section names nor wipe out the upper duration/date header row."""
    html = """<html><body>
    <p>CONDENSED CONSOLIDATED INTERIM STATEMENTS OF INCOME (in millions of U.S. dollars)</p>
    <table>
      <tr><td></td><td colspan="2">For the three months ended June 30,</td>
          <td colspan="2">For the six months ended June 30,</td></tr>
      <tr><td>\u200b</td><td>\u200b</td><td>\u200b</td><td>\u200b</td><td>\u200b</td></tr>
      <tr><td></td><td>2026</td><td>2025</td><td>2026</td><td>2025</td></tr>
      <tr><td>\u200b</td></tr>
      <tr><td>Revenue</td></tr>
      <tr><td>Total revenue</td><td>580.9</td><td>369.4</td><td>1,231.6</td><td>737.8</td></tr>
    </table>
    <p>CONDENSED CONSOLIDATED INTERIM STATEMENTS OF FINANCIAL POSITION (in millions)</p>
    <table>
      <tr><td></td><td>As at June 30,</td><td>As at December 31,</td></tr>
      <tr><td>\u200b</td><td>\u200b</td><td>\u200b</td></tr>
      <tr><td></td><td>2026</td><td>2025</td></tr>
      <tr><td>ASSETS</td></tr>
      <tr><td>Cash and cash equivalents</td><td>1,014.2</td><td>670.9</td></tr>
    </table>
    </body></html>"""
    income, balance = tables.parse(html, fye_month=12)
    assert [(c.months, c.period_end, c.value) for c in income.cells] == [
        (3, "2026-06-30", 580.9),
        (3, "2025-06-30", 369.4),
        (6, "2026-06-30", 1231.6),
        (6, "2025-06-30", 737.8),
    ]
    assert income.rows[0][1] == "Revenue"
    assert [(c.months, c.period_end, c.instant, c.value) for c in balance.cells] == [
        (None, "2026-06-30", True, 1014.2),
        (None, "2025-12-31", True, 670.9),
    ]


def test_bare_year_columns_inherit_from_caption_banner_and_context() -> None:
    """Bare-year columns inherit single-span cash flows, dual-span P&L, and dated balance sheets,
    while refusing ambiguous repeated-year quarterly tables and ignoring prose footnote dates."""
    html = """<html><body>
    <p>Stock split completed on October 9, 2025. Statements for the three and six months ended June 30 (in millions)</p>
    <table>
      <tr><td></td><td>2026</td><td>2025</td><td>2026</td><td>2025</td></tr>
      <tr><td>Total revenue</td><td>580.9</td><td>369.4</td><td>1,231.6</td><td>737.8</td></tr>
    </table>
    <table>
      <caption>CONSOLIDATED STATEMENTS OF CASH FLOWS — FOR THE NINE MONTHS ENDED SEP. 30 (MILLIONS)</caption>
      <tr><td></td><td>2026</td><td>2025</td></tr>
      <tr><td>Operating activities</td><td>3,805</td><td>6,713</td></tr>
    </table>
    <table>
      <tr><td colspan="3">CONSOLIDATED BALANCE SHEETS AS AT SEP. 30, 2026 AND DEC. 31, 2025 (MILLIONS)</td></tr>
      <tr><td></td><td>2026</td><td>2025</td></tr>
      <tr><td>Total equity</td><td>166,194</td><td>165,383</td></tr>
    </table>
    <p>Quarterly summary for the three months ended September 30 (in millions)</p>
    <table>
      <tr><td></td><td>2026</td><td>2026</td><td>2026</td><td>2025</td></tr>
      <tr><td>Revenues</td><td>20,691</td><td>19,406</td><td>18,580</td><td>20,156</td></tr>
    </table>
    </body></html>"""
    pnl, cf, bs, quarterly = tables.parse(html, fye_month=12)
    assert [(c.months, c.period_end, c.value) for c in pnl.cells] == [
        (3, "2026-06-30", 580.9),
        (3, "2025-06-30", 369.4),
        (6, "2026-06-30", 1231.6),
        (6, "2025-06-30", 737.8),
    ]
    assert [(c.months, c.period_end, c.instant) for c in cf.cells] == [
        (9, "2026-09-30", False),
        (9, "2025-09-30", False),
    ]
    assert [(c.months, c.period_end, c.instant) for c in bs.cells] == [
        (None, "2026-09-30", True),
        (None, "2025-12-31", True),
    ]
    # Repeated identical years in one group stay unresolved rather than misfiling Q1/Q2 as Q3
    assert all(c.period_end is None for c in quarterly.cells)


def test_unique_yearless_duration_header_inherits_full_date_while_ambiguous_stays_none() -> None:
    html = """<html><body>
    <table>
      <tr><td colspan="3">FOR THE PERIODS ENDED SEP. 30, 2026 (MILLIONS)</td></tr>
      <tr><td></td><td>Three Months Ended</td><td>Nine Months Ended</td></tr>
      <tr><td>Revenues</td><td>20,691</td><td>58,677</td></tr>
    </table>
    <table>
      <tr><td colspan="3">FOR THE PERIODS ENDED SEP. 30, 2026 (MILLIONS)</td></tr>
      <tr><td></td><td>Three Months Ended</td><td>Three Months Ended</td></tr>
      <tr><td>Revenues</td><td>20,691</td><td>18,917</td></tr>
    </table>
    </body></html>"""
    unique, ambiguous = tables.parse(html, fye_month=12)
    assert [(c.months, c.period_end) for c in unique.cells] == [
        (3, "2026-09-30"),
        (9, "2026-09-30"),
    ]
    assert all(c.period_end is None for c in ambiguous.cells)


def test_currency_gutter_column_inherits_adjacent_year_header() -> None:
    """When a year header sits over the '$' gutter column and leaves the adjacent value column
    blank, the value cell inherits the year header."""
    html = """<html><body><p>(in millions)</p><table>
    <tr><td></td><td colspan="4">Three Months Ended September 30,</td></tr>
    <tr><td></td><td>2026</td><td></td><td>2025</td><td></td></tr>
    <tr><td>Revenues</td><td>$</td><td>20,691</td><td>$</td><td>18,917</td></tr>
    </table></body></html>"""
    (table,) = tables.parse(html, fye_month=12)
    assert [(c.header, c.months, c.period_end, c.value) for c in table.cells] == [
        ("Three Months Ended September 30, 2026", 3, "2026-09-30", 20691.0),
        ("Three Months Ended September 30, 2025", 3, "2025-09-30", 18917.0),
    ]


def test_lvmuy_first_n_months_and_space_thousands_and_plus_percents() -> None:
    """LVMUY Table 0 uses 'First 9 months YYYY', space-separated thousands ('58 090'),
    leading '+' percentages ('+3%'), and 'Change ...' columns."""
    html = """<html><body><table>
    <tr>
      <th>In millions of euros</th>
      <th>First 9 months 2025</th>
      <th>First 9 months 2026</th>
      <th colspan="2">Change First 9 months 2026/2025 Reported Organic*</th>
      <th>Change Q3 2026/ Q3 2025 Organic*</th>
    </tr>
    <tr>
      <td>Wines &amp; Spirits</td><td>3 917</td><td>4 027</td><td>+3%</td><td>+5%</td><td>+6%</td>
    </tr>
    <tr>
      <td>Total LVMH</td><td>58 090</td><td>57 148</td><td>-2%</td><td>+2%</td><td>+1%</td>
    </tr>
    </table></body></html>"""
    (table,) = tables.parse(html, fye_month=12)
    assert table.scale == 1e6
    totals = [c for c in table.cells if c.label == "Total LVMH"]
    assert [(c.value, c.percent, c.months, c.period_end, c.change) for c in totals] == [
        (58090.0, False, 9, "2025-09-30", False),
        (57148.0, False, 9, "2026-09-30", False),
        (-2.0, True, 9, "2026-09-30", True),
        (2.0, True, 9, "2026-09-30", True),
        (1.0, True, 3, "2026-09-30", True),
    ]


def test_context_prose_footnote_date_does_not_override_quarter_label() -> None:
    """Prose dates like 'October 9, 2025' in preceding text are ignored in strict context mode;
    explicit quarter labels like 'INTERIM REPORT Q3 2026' still supply month/day."""
    html = """<html><body>
    <p>INTERIM REPORT Q3 2026. Adjusted for the stock split completed on October 9, 2025.</p>
    <table>
      <tr><td></td><td colspan="2">Three Months Ended</td></tr>
      <tr><td></td><td>2026</td><td>2025</td></tr>
      <tr><td colspan="3">(MILLIONS)</td></tr>
      <tr><td>Revenues</td><td>20,691</td><td>18,917</td></tr>
    </table></body></html>"""
    (table,) = tables.parse(html, fye_month=12)
    assert [(c.months, c.period_end) for c in table.cells] == [
        (3, "2026-09-30"),
        (3, "2025-09-30"),
    ]


@pytest.mark.parametrize(
    ("header", "fye", "expected"),
    [
        ("First 9 months 2026", 12, tables.Period(9, "2026-09-30", False)),
        ("First nine months of 2025", 12, tables.Period(9, "2025-09-30", False)),
        ("First half 2026", 12, tables.Period(6, "2026-06-30", False)),
        ("Second half 2025", 12, tables.Period(6, "2025-12-31", False)),
        ("Full-year 2025", 12, tables.Period(12, "2025-12-31", False)),
        ("First 6 months 2026", 3, tables.Period(6, "2025-09-30", False)),
    ],
)
def test_period_natural_language_ytd_and_half_headers(
    header: str, fye: int, expected: tables.Period
) -> None:
    assert tables.period(header, fye) == expected
