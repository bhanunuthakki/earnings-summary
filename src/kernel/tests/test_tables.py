"""Table-header period inheritance, HTML structure edge cases, and European formats (pure)."""

from __future__ import annotations

from dataclasses import asdict

import pytest

from kernel import artifacts, extract, release, tables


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
        ("First-half 2025", 12, tables.Period(6, "2025-06-30", False)),
        ("1st-half 2026", 12, tables.Period(6, "2026-06-30", False)),
        ("Second half 2025", 12, tables.Period(6, "2025-12-31", False)),
        ("2nd-half 2025", 12, tables.Period(6, "2025-12-31", False)),
        ("First-half of FY 2026", 3, tables.Period(6, "2025-09-30", False)),
        ("Full-year 2025", 12, tables.Period(12, "2025-12-31", False)),
        ("First 6 months 2026", 3, tables.Period(6, "2025-09-30", False)),
    ],
)
def test_period_natural_language_ytd_and_half_headers(
    header: str, fye: int, expected: tables.Period
) -> None:
    assert tables.period(header, fye) == expected


def test_lvmuy_hyphenated_first_half_and_dual_reported_organic_split() -> None:
    """Hyphenated 'First-half YYYY' headers parse as 6M and colspan='2' 'Reported Organic*'
    splits into distinct Reported and Organic* headers."""
    html = """<html><body>
    <p>Revenue by business group changed as follows:</p>
    <table>
      <tr>
        <th>In millions of euros</th>
        <th>First-half 2025</th>
        <th>First-half 2026</th>
        <th colspan="2">% Change First-half 2026/2025 Reported Organic*</th>
        <th>% Change Q2 2026 / Q2 2025 Organic*</th>
      </tr>
      <tr>
        <td>Fashion &amp; Leather Goods</td>
        <td>19 115</td><td>18 200</td><td>-5%</td><td>-2%</td><td>+1%</td>
      </tr>
      <tr>
        <td>Total LVMH</td>
        <td>39 810</td><td>40 120</td><td>+1%</td><td>+3%</td><td>+2%</td>
      </tr>
    </table></body></html>"""
    (table,) = tables.parse(html, fye_month=12)
    assert table.scale == 1e6
    totals = [c for c in table.cells if c.label == "Total LVMH"]
    assert [(c.header, c.months, c.period_end, c.change, c.value) for c in totals] == [
        ("First-half 2025", 6, "2025-06-30", False, 39810.0),
        ("First-half 2026", 6, "2026-06-30", False, 40120.0),
        ("% Change First-half 2026/2025 Reported", 6, "2026-06-30", True, 1.0),
        ("% Change First-half 2026/2025 Organic*", 6, "2026-06-30", True, 3.0),
        ("% Change Q2 2026 / Q2 2025 Organic*", 3, "2026-06-30", True, 2.0),
    ]
    assert "organic" not in totals[2].header.lower()
    assert "organic" in totals[3].header.lower()


def test_bare_year_fy_columns_with_change_year_pair_and_guards() -> None:
    """Bare-year FY columns paired with 'Change YYYY/YYYY' resolve to 12M FY while unguarded
    bare-year tables (missing YYYY/YYYY pair, sub-annual span, or duplicate years) stay None."""
    html = """<html><body>
    <p>Financial highlights</p>
    <table>
      <tr><th>In millions of euros</th><th>2023</th><th>2024</th><th>Change 2024/2023</th></tr>
      <tr><td>Revenue</td><td>86 153</td><td>84 683</td><td>-2%</td></tr>
    </table>
    <p>Revenue by business group changed as follows:</p>
    <table>
      <tr>
        <th>In millions of euros</th>
        <th>2023</th>
        <th>2024</th>
        <th colspan="2">Change 2024/2023 Reported Organic*</th>
      </tr>
      <tr><td>Total LVMH</td><td>86 153</td><td>84 683</td><td>-2%</td><td>+1%</td></tr>
    </table>
    <p>Unresolved interim table without YYYY/YYYY change</p>
    <table>
      <tr><th></th><th>2025</th><th>2026</th><th>Change</th></tr>
      <tr><td>Revenue</td><td>100</td><td>110</td><td>+10%</td></tr>
    </table>
    <p>Mixed sub-annual table must not treat bare years as FY</p>
    <table>
      <tr><th></th><th>2025</th><th>2026</th><th>Q3 2026</th><th>Change 2026/2025</th></tr>
      <tr><td>Revenue</td><td>100</td><td>110</td><td>30</td><td>+10%</td></tr>
    </table>
    </body></html>"""
    t0, t1, t2, t3 = tables.parse(html, fye_month=12)
    assert [t.index for t in (t0, t1, t2, t3)] == [0, 1, 2, 3]
    assert [(c.months, c.period_end, c.change, c.value) for c in t0.cells] == [
        (12, "2023-12-31", False, 86153.0),
        (12, "2024-12-31", False, 84683.0),
        (12, "2024-12-31", True, -2.0),
    ]
    assert [(c.header, c.months, c.period_end, c.change, c.value) for c in t1.cells] == [
        ("2023", 12, "2023-12-31", False, 86153.0),
        ("2024", 12, "2024-12-31", False, 84683.0),
        ("Change 2024/2023 Reported", 12, "2024-12-31", True, -2.0),
        ("Change 2024/2023 Organic*", 12, "2024-12-31", True, 1.0),
    ]
    assert all(c.period_end is None for c in t2.cells)
    assert [c.period_end for c in t3.cells] == [None, None, "2026-09-30", None]

    # Non-December FYE resolves bare-year FY to that FYE month-end
    (march_fy,) = tables.parse(
        "<table><tr><th></th><th>2025</th><th>2026</th><th>Change: 2026/2025</th></tr>"
        "<tr><td>Net sales</td><td>1,000</td><td>1,200</td><td>+20%</td></tr></table>",
        fye_month=3,
    )
    assert [(c.months, c.period_end, c.change) for c in march_fy.cells] == [
        (12, "2025-03-31", False),
        (12, "2026-03-31", False),
        (12, "2026-03-31", True),
    ]


def _positioned_pdf(items: list[tuple[float, float, str]], *, font: str = "Helvetica") -> bytes:
    """Build a minimal single-page PDF with text fragments at explicit (x, y) coordinates."""
    ops: list[str] = []
    for x, y, text in items:
        escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        ops.append(f"BT /F1 10 Tf 1 0 0 1 {x:.1f} {y:.1f} Tm ({escaped}) Tj ET")
    stream = "\n".join(ops).encode("latin-1")
    parts: list[bytes] = [b"%PDF-1.4\n"]
    offsets: list[int] = [0]

    def add(obj: bytes) -> None:
        offsets.append(sum(len(p) for p in parts))
        parts.append(obj)

    add(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    add(b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n")
    add(
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
    )
    add(f"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /{font} >>\nendobj\n".encode("ascii"))
    add(
        f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
        + stream
        + b"\nendstream\nendobj\n"
    )
    xref_pos = sum(len(p) for p in parts)
    parts.append(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        parts.append(f"{off:010d} 00000 n \n".encode("ascii"))
    parts.append(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "ascii"
        )
    )
    return b"".join(parts)


def test_pdf_pages_reconstructs_visual_rows_for_out_of_order_content_stream() -> None:
    """Detached labels emitted late in a PDF content stream snap back onto their visual row
    within +/-3pt without gluing onto adjacent numeric columns."""
    pdf = _positioned_pdf(
        [
            (48, 760, "Consolidated Statements of Income"),
            (480, 745, "million yen"),
            (60, 725, "Description"),
            (280, 725, "Six months ended September 30, 2025"),
            (440, 725, "Six months ended September 30, 2026"),
            (60, 700, "Net sales"),
            (360, 700, "1,099,565"),
            (480, 700, "966,041"),
            # Numbers emitted before their detached labels, with slight y jitter (+/-1.5pt)
            (360, 680.0, "253,284"),
            (480, 680.0, "269,959"),
            (360, 660.0, "145,181"),
            (480, 660.0, "216,500"),
            (360, 640.0, "198,936"),
            (480, 640.0, "220,917"),
            # Detached labels emitted at bottom of stream
            (60, 681.5, "Selling, general and administrative expenses"),
            (60, 661.0, "Operating profit"),
            (60, 639.0, "Profit attributable to owners of parent"),
        ]
    )
    pages = tables.pdf_pages(pdf)
    lines = pages[0].splitlines()
    assert "Selling, general and administrative expenses 253,284 269,959" in lines
    assert "Operating profit 145,181 216,500" in lines
    assert "Profit attributable to owners of parent 198,936 220,917" in lines
    rows = extract.page_rows(pdf, document_id=1)
    assert len(rows) == 1
    assert "Selling, general and administrative expenses 253,284 269,959" in str(rows[0]["text"])
    assert "Profit attributable to owners of parent 198,936 220,917" in str(rows[0]["text"])

    (table,) = tables.text_tables(" ".join(" ".join(pages).split()), fye_month=3)
    assert table.scale == 1e6 and table.currency == "JPY"
    by_label = {
        lbl: [(c.months, c.period_end, c.value) for c in cells] for lbl, _, cells in table.rows
    }
    assert by_label["Net sales"] == [(6, "2025-09-30", 1099565.0), (6, "2026-09-30", 966041.0)]
    assert by_label["Selling, general and administrative expenses"] == [
        (6, "2025-09-30", 253284.0),
        (6, "2026-09-30", 269959.0),
    ]
    assert by_label["Operating profit"] == [
        (6, "2025-09-30", 145181.0),
        (6, "2026-09-30", 216500.0),
    ]
    assert by_label["Profit attributable to owners of parent"] == [
        (6, "2025-09-30", 198936.0),
        (6, "2026-09-30", 220917.0),
    ]


def test_chunks_does_not_split_inside_unclosed_parenthetical() -> None:
    lead = "A" * 1470 + '. Shipment (Kpcs, 12"-equiv. Wafer) 4,476 4,336 4,085. Next sentence.'
    chunks = list(extract._chunks(lead, limit=1500))  # pyright: ignore[reportPrivateUsage]
    assert len(chunks) == 2
    assert 'Shipment (Kpcs, 12"-equiv. Wafer)' in chunks[0]
    assert chunks[1] == "Next sentence."
    # An unmatched "(" in malformed HTML is still bounded so chunks never grow without limit.
    unmatched = "(" + " ".join("word." for _ in range(800))
    bounded = list(extract._chunks(unmatched, limit=1500))  # pyright: ignore[reportPrivateUsage]
    assert len(bounded) >= 2


def test_pdf_pages_falls_back_when_visitor_emits_no_fragments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pypdf

    class _EmptyVisitorPage:
        def extract_text(self, *, visitor_text: object = None) -> str:
            return "fallback plain text"

    class _FakeReader:
        pages: list[_EmptyVisitorPage]

        def __init__(self, _stream: object) -> None:
            self.pages = [_EmptyVisitorPage()]

    monkeypatch.setattr(pypdf, "PdfReader", _FakeReader)
    assert tables.pdf_pages(b"%PDF-1.4") == ["fallback plain text"]


def test_text_tables_multi_column_dated_duration_and_instant_balance_sheet_headers() -> None:
    """text_tables parses repeated Month DD, YYYY and DD Month YYYY duration headers,
    instant As of/As at balance-sheet headers (instant=True, change=False), and million yen /
    US$'000 / USD'000 scale and currency indicators."""
    ntdoy_text = (
        "Consolidated Results for the Six Months Ended September 30, 2025 and 2026 "
        "Six months ended September 30, 2026 966,041 (12.1) 216,500 49.1 "
        "Consolidated Balance Sheets million yen Description "
        "As of March 31, 2026 As of September 30, 2026 "
        "Cash and deposits 1,791,802 1,553,865 "
        "Total shareholders' equity 2,663,163 2,680,648 "
        "Consolidated Statements of Income million yen Description "
        "Six months ended September 30, 2025 Six months ended September 30, 2026 "
        "Net sales 1,099,565 966,041 "
        "Operating profit 145,181 216,500"
    )
    bs, pnl = tables.text_tables(ntdoy_text, fye_month=3)
    assert bs.scale == 1e6 and bs.currency == "JPY"
    eq = [c for c in bs.cells if c.label == "Total shareholders' equity"]
    assert [(c.months, c.period_end, c.instant, c.change, c.value) for c in eq] == [
        (None, "2026-03-31", True, False, 2663163.0),
        (None, "2026-09-30", True, False, 2680648.0),
    ]
    assert pnl.scale == 1e6 and pnl.currency == "JPY"
    sales = [c for c in pnl.cells if c.label == "Net sales"]
    assert [(c.months, c.period_end, c.instant, c.change, c.value) for c in sales] == [
        (6, "2025-09-30", False, False, 1099565.0),
        (6, "2026-09-30", False, False, 966041.0),
    ]

    # Repeated DD Month YYYY duration + As at DD Month YYYY instant + USD'000 / US$'000
    hk_repeated = (
        "Results announcement for the six months ended 30 June 2026, together with comparatives. "
        "Income Statement Six months ended 30 June 2026 Six months ended 30 June 2025 "
        "US$'000 US$'000 "
        "Revenue 404,216 518,773 "
        "Gross profit 206,711 320,631 "
        "Balance Sheet As at 30 June 2026 As at 31 December 2025 "
        "USD'000 USD'000 "
        "Total equity 3,893,098 3,964,690"
    )
    hk_pnl, hk_bs = tables.text_tables(hk_repeated, fye_month=12)
    assert hk_pnl.scale == 1e3 and hk_pnl.currency == "USD"
    assert [(c.months, c.period_end, c.instant, c.value) for c in hk_pnl.cells[:2]] == [
        (6, "2026-06-30", False, 404216.0),
        (6, "2025-06-30", False, 518773.0),
    ]
    assert hk_bs.scale == 1e3 and hk_bs.currency == "USD"
    assert [(c.months, c.period_end, c.instant, c.change, c.value) for c in hk_bs.cells] == [
        (None, "2026-06-30", True, False, 3893098.0),
        (None, "2025-12-31", True, False, 3964690.0),
    ]


def test_text_tables_hkex_dd_month_notes_split_scale_parens_and_page_number_tail() -> None:
    """HKEX two-row DD Month headers, split US$’ 000 sub-headers, Note column integers,
    spaced accounting parens '(406,322 )', CONTINUING OPERATIONS prefix, and trailing page
    numbers extract cleanly."""
    hkex_text = (
        "The Board announces audited results for the year ended 31 December 2025 as follows: "
        "CONSOLIDATED STATEMENT OF PROFIT OR LOSS "
        "Year ended 31 December 2025 2024 (Audited) (Audited) Notes US$\u2019 000 US$\u2019000 "
        "CONTINUING OPERATIONS "
        "REVENUE 4 959,526 594,486 "
        "Cost of sales (406,322 ) (322,361 ) "
        "Gross profit 553,204 272,125 "
        "3 "
        "CONSOLIDATED STATEMENT OF FINANCIAL POSITION "
        "31 December 31 December 2025 2024 Notes US$\u2019000 US$\u2019000 "
        "Cash and cash equivalents 15 142,488 131,990 "
        "TOTAL EQUITY 3,964,690 4,323,362 "
        "7 "
        "NOTES TO FINANCIAL STATEMENTS"
    )
    pnl, bs = tables.text_tables(hkex_text, fye_month=12)
    assert pnl.scale == 1e3 and pnl.currency == "USD"
    assert [(lbl, sec, [c.value for c in cells]) for lbl, sec, cells in pnl.rows] == [
        ("REVENUE", "CONTINUING OPERATIONS", [959526.0, 594486.0]),
        ("Cost of sales", "", [-406322.0, -322361.0]),
        ("Gross profit", "", [553204.0, 272125.0]),
    ]
    assert bs.scale == 1e3 and bs.currency == "USD"
    eq = [c for c in bs.cells if c.label == "TOTAL EQUITY"]
    assert [(c.months, c.period_end, c.instant, c.change, c.value) for c in eq] == [
        (None, "2025-12-31", True, False, 3964690.0),
        (None, "2024-12-31", True, False, 4323362.0),
    ]


def test_text_tables_restated_subheaders_and_tracked_uppercase_pdf_headers() -> None:
    """(Restated) comparative subheaders (before or after Notes/US$'000) are consumed cleanly,
    and wide tracked bold uppercase PDF headers do not split mid-word."""
    fy24_restated = (
        "CONSOLIDATED STATEMENT OF PROFIT OR LOSS "
        "Year ended December 31, 2024 2023 (Restated) Notes US$\u2019000 US$\u2019000 "
        "CONTINUING OPERATIONS "
        "REVENUE 4 594,486 560,480 "
        "Gross profit 272,125 270,629 "
        "CONSOLIDATED STATEMENT OF PROFIT OR LOSS (CONTINUED) "
        "Year ended December 31, 2024 2023 (Restated) US$\u2019000 US$\u2019000 "
        "PROFIT/(LOSS) FOR THE YEAR 2,855,287 (355,121 )"
    )
    t_pnl, t_cont = tables.text_tables(fy24_restated, fye_month=12)
    assert t_pnl.scale == 1e3 and t_pnl.currency == "USD"
    assert [(lbl, sec, [c.value for c in cells]) for lbl, sec, cells in t_pnl.rows] == [
        ("REVENUE", "CONTINUING OPERATIONS", [594486.0, 560480.0]),
        ("Gross profit", "", [272125.0, 270629.0]),
    ]
    assert t_cont.scale == 1e3 and t_cont.currency == "USD"
    assert [(lbl, [c.value for c in cells]) for lbl, _, cells in t_cont.rows] == [
        ("PROFIT/(LOSS) FOR THE YEAR", [2855287.0, -355121.0]),
    ]

    # Synthetic PDF reproducing wide tracked uppercase ("CONTINU"+"ING" "OPERATION"+"S")
    # plus "(Restated)" appearing after "Notes US$'000 US$'000"
    pdf = _positioned_pdf(
        [
            (41.4, 760, "INTERIM CONDENSED CONSOLIDATED STATEMENT OF PROFIT OR LOSS"),
            (378.3, 740, "For the six months ended June 30,"),
            (419.9, 725, "2025"),
            (519.2, 725, "2024"),
            (388.9, 710, "(Unaudited)"),
            (491.6, 710, "(Unaudited)"),
            (308.6, 695, "Notes"),
            (401.5, 695, "US$'"),
            (422.1, 695, "000"),
            (502.7, 695, "US$'000"),
            (498.7, 680, "(Restated)"),
            (46.1, 665, "CONTINU"),
            (91.7, 665, "ING"),
            (110.5, 665, " "),
            (114.6, 665, "OPERATION"),
            (175.2, 665, "S"),
            (46.1, 650, "REVENUE"),
            (317.4, 650, "4"),
            (406.9, 650, "518,773"),
            (507.0, 650, "285,160"),
        ],
        font="Helvetica-Bold",
    )
    pages = tables.pdf_pages(pdf)
    assert "CONTINUING OPERATIONS" in pages[0].splitlines()
    (h1_table,) = tables.text_tables(" ".join(" ".join(pages).split()), fye_month=12)
    assert h1_table.scale == 1e3 and h1_table.currency == "USD"
    assert [(lbl, sec, [c.value for c in cells]) for lbl, sec, cells in h1_table.rows] == [
        ("REVENUE", "CONTINUING OPERATIONS", [518773.0, 285160.0]),
    ]


def test_month_year_headers_end_at_the_month_end_and_keep_every_year_column() -> None:
    """VFC heads its columns "June 2026"; "June 20" once took the year and shifted the columns."""
    pnl, balance = tables.text_tables(
        "(In thousands) Three Months Ended June 2026 2025 "
        "Revenues $ 1,669,379 $ 1,760,666 Cost of goods sold 752,335 811,664 "
        "Condensed Consolidated Balance Sheets (In thousands) June 2026 March 2026 June 2025 "
        "ASSETS Inventories 1,899,470 1,371,274 2,135,478",
        fye_month=3,
    )
    assert [(c.months, c.period_end, c.value) for c in pnl.cells[:2]] == [
        (3, "2026-06-30", 1669379.0),
        (3, "2025-06-30", 1760666.0),
    ]
    assert [(c.period_end, c.instant, c.value) for c in balance.cells] == [
        ("2026-06-30", True, 1899470.0),
        ("2026-03-31", True, 1371274.0),
        ("2025-06-30", True, 2135478.0),
    ]
    (repeated,) = tables.text_tables(
        "Three Months Ended June 2026 Three Months Ended June 2025 Revenues 1,669 1,761"
    )
    assert [(c.months, c.period_end) for c in repeated.cells] == [
        (3, "2026-06-30"),
        (3, "2025-06-30"),
    ]

    html = """<table>
      <tr><td></td><td colspan="2">Three Months Ended June</td></tr>
      <tr><td></td><td>2026</td><td>2025</td></tr>
      <tr><td>Revenues</td><td>1,669</td><td>1,761</td></tr></table>
    <table><tr><td></td><td>Three Months Ended June 2026</td><td>September 2025</td></tr>
      <tr><td>Revenues</td><td>1,669</td><td>2,802</td></tr></table>"""
    stacked, single = tables.parse(html, fye_month=3)
    assert [(c.months, c.period_end) for c in stacked.cells] == [
        (3, "2026-06-30"),
        (3, "2025-06-30"),
    ]
    assert [(c.months, c.period_end) for c in single.cells] == [
        (3, "2026-06-30"),
        (None, "2025-09-30"),
    ]
    # the days wrapped onto the line above: 26-week figures, not balances at a month end
    wrapped = "26 weeks to 1 26 weeks to 2 August 2026 August 2025 Finance income 8 6"
    assert tables.text_tables(wrapped) == []
    assert tables.period("Year Ended February 2027", 2) == tables.Period(12, "2027-02-28", False)
    assert tables.period("April to June 2026", 12) == tables.Period(None, None, False)
    # year columns this parser cannot pair with their span are not balances at a month end
    for span in ("Quarter", "Fiscal Year"):
        assert tables.text_tables(f"{span} Ended June 2026 June 2025 Revenues 8 6") == []
    (paged,) = tables.text_tables("page 5 June 2026 March 2026 June 2025 Inventories 8 6 7")
    assert [c.period_end for c in paged.cells] == ["2026-06-30", "2026-03-31", "2025-06-30"]


@pytest.mark.parametrize(
    ("header", "months", "end"),
    [
        ("13 weeks ended 28 September 2025", 3, "2025-09-28"),
        ("26 weeks to 1 August 2026", 6, "2026-08-01"),
        ("52 weeks ended 3 January 2026", 12, "2026-01-03"),
        ("28th September 2025", None, "2025-09-28"),
        ("Three Months Ended September 28th, 2025", 3, "2025-09-28"),
        ("31 June 2026", None, None),
        ("1 August 2026 2 August 2025", None, None),
    ],
)
def test_html_header_dates_keep_their_stated_day(
    header: str, months: int | None, end: str | None
) -> None:
    """A day before the month, or an ordinal, is that day and never the month end."""
    (table,) = tables.parse(
        f"<table><tr><td></td><td>{header}</td><td>2024</td></tr>"
        "<tr><td>Revenue</td><td>8</td><td>6</td></tr></table>"
    )
    assert (table.cells[0].months, table.cells[0].period_end) == (months, end)


@pytest.mark.parametrize(
    ("caption", "ends"),
    [
        ("As at 28 September 2025 and 29 September 2024", ["2025-09-28", "2024-09-29"]),
        ("As at 28 September 2025", [None, None]),
        ("Three months ended September 28th", ["2025-09-28", "2024-09-28"]),
        ("As at June 2025 and June 2024", ["2025-06-30", "2024-06-30"]),
    ],
)
def test_caption_dates_keep_their_stated_day_over_bare_years(
    caption: str, ends: list[str | None]
) -> None:
    rows = "<tr><td></td><td>2025</td><td>2024</td></tr><tr><td>Cash</td><td>8</td><td>6</td></tr>"
    for lead in (f"<caption>{caption}</caption>", f"<tr><td>{caption}</td></tr>"):
        (table,) = tables.parse(f"<table>{lead}{rows}</table>")
        assert [c.period_end for c in table.cells] == ends


@pytest.mark.parametrize("offset", [5.0, 4.0, -4.0, -5.0])
def test_pdf_figures_drawn_off_their_label_line_stay_on_their_own_row(offset: float) -> None:
    """DLO drew figures above their labels, and "Revenues" took the cost of services."""
    rows = [
        ("Revenues", "282,483", "185,774"),
        ("Cost of services", "(179,294)", "(107,594)"),
        ("Gross profit", "103,189", "78,180"),
        ("Impairment loss", "-", "(8)"),
    ]
    items: list[tuple[float, float, str]] = [
        (60, 760, "$ in thousands"),
        (300, 745, "Three months ended September 30"),
        (320, 730, "2025"),
        (420, 730, "2024"),
        (60, 715, "Continuing operations"),
    ]
    for index, (label, now, then) in enumerate(rows):
        y = 700.0 - 12 * index
        items += [(60, y, label), (320, y + offset, now), (420, y + offset, then)]
    (page,) = tables.pdf_pages(_positioned_pdf(items))
    lines = page.splitlines()
    assert lines[:4] == [
        "$ in thousands",
        "Three months ended September 30",
        "2025 2024",
        "Continuing operations",
    ]
    assert lines[4:] == [" ".join(row) for row in rows]
    (table,) = tables.text_tables(" ".join(page.split()))
    assert [(label, [c.value for c in cells]) for label, _, cells in table.rows] == [
        ("Revenues", [282483.0, 185774.0]),
        ("Cost of services", [-179294.0, -107594.0]),
        ("Gross profit", [103189.0, 78180.0]),
        ("Impairment loss", [-8.0]),
    ]


@pytest.mark.parametrize("offset", [5.0, -5.0])
def test_pdf_balance_sheet_totals_drawn_off_their_line_stay_on_their_own_row(offset: float) -> None:
    """DLO's "TOTAL EQUITY" took the 1,408,753 of total assets."""
    rows = [
        ("TOTAL EQUITY", "528,490", "487,634"),
        ("TOTAL ASSETS", "1,408,753", "1,152,047"),
        ("TOTAL LIABILITIES", "880,263", "664,413"),
    ]
    items: list[tuple[float, float, str]] = [
        (60, 760, "$ in thousands"),
        (280, 745, "As of September 30, 2025"),
        (440, 745, "As of December 31, 2024"),
    ]
    for index, (label, now, then) in enumerate(rows):
        y = 700.0 - 12 * index
        items += [(60, y, label), (320, y + offset, now), (460, y + offset, then)]
    (page,) = tables.pdf_pages(_positioned_pdf(items))
    (table,) = tables.text_tables(" ".join(page.split()))
    assert [(label, [c.value for c in cells]) for label, _, cells in table.rows] == [
        ("TOTAL EQUITY", [528490.0, 487634.0]),
        ("TOTAL ASSETS", [1408753.0, 1152047.0]),
        ("TOTAL LIABILITIES", [880263.0, 664413.0]),
    ]


def test_text_statement_with_labels_one_row_off_is_refused() -> None:
    """Figures read before their labels leave revenue negative over a positive cost."""
    header = "$ in thousands Three months ended September 30 2025 2024 "
    shifted = "282,483 185,774 Revenues (179,294) (107,594) Cost of services 103,189 78,180"
    assert tables.text_tables(header + shifted + " Gross profit") == []
    right = "Revenues 282,483 185,774 Cost of services (179,294) (107,594)"
    assert len(tables.text_tables(header + right)) == 1


def _release_metrics(table: tables.Table) -> set[str]:
    rows = release.facts_from_tables(
        [table],
        [1],
        ticker="QCOM",
        issuer_id=1,
        document_id=1,
        captured_at="2025-11-05T00:00:00+00:00",
        fye_month=9,
    )
    return {str(row["metric_key"]) for row in rows}


def test_hidden_cells_take_no_column_and_per_share_sections_take_no_scale() -> None:
    """QCOM's statement hides one cell in the row of spans and five in the rows below it, so
    "Twelve Months Ended" once sat over the fourth quarter. Its EPS rows say only "Net income"."""
    hidden = '<td colspan="3" style="display:none"></td>'
    gap = '<td colspan="3"></td>'

    def row(label: str, *values: str) -> str:
        cells = gap.join(f"<td>$</td><td>{value}</td><td></td>" for value in values)
        return f'<tr><td colspan="3">{label}</td>{hidden * 5}{cells}</tr>'

    dates = gap.join(
        f'<td colspan="3">September {day}</td>' for day in ("28, 2025", "29, 2024") * 2
    )
    html = f"""<p>(In millions, except per share data)</p><table>
      <tr><td colspan="3"></td>{hidden}<td colspan="9">Three Months Ended</td>{gap}
          <td colspan="9">Twelve Months Ended</td></tr>
      <tr><td colspan="3"></td>{hidden * 5}{dates}</tr>
      <tr><td colspan="3">Revenues:</td></tr>
      {row("Total revenues", "11,270", "10,244", "44,284", "38,962")}
      <tr><td colspan="3">Diluted (loss) earnings per share:</td></tr>
      {row("Net income", "(2.89)", "2.59", "5.01", "8.97")}
      {row("Diluted", "125", "118", "1,234", "1,190")}
      {row("Free cash flow", "3,609", "2,307", "12,820", "11,161")}
      {row("Adjusted EBITDA", "512.3", "498.1", "901.4", "880.2")}
      <tr><td colspan="3">Shares used in per share calculations:</td></tr>
      {row("Diluted", "1,078", "1,129", "1,105", "1,130")}
    </table>"""
    (table,) = tables.parse(html, fye_month=9)
    periods = [(3, "2025-09-28"), (3, "2024-09-29"), (12, "2025-09-28"), (12, "2024-09-29")]
    assert all([(c.months, c.period_end) for c in cells] == periods for *_, cells in table.rows)
    revenue, eps, whole, cash, ebitda, shares = (
        [(c.value, c.scale) for c in cells] for *_, cells in table.rows
    )
    assert revenue == [(11270.0, 1e6), (10244.0, 1e6), (44284.0, 1e6), (38962.0, 1e6)]
    assert eps == [(-2.89, 1.0), (2.59, 1.0), (5.01, 1.0), (8.97, 1.0)]
    assert whole == [(125.0, 1.0), (118.0, 1.0), (1234.0, 1.0), (1190.0, 1.0)]  # KRW, JPY
    assert {scale for _, scale in cash + ebitda + shares} == {1e6}  # money and counts below EPS
    assert _release_metrics(table) == {
        "fin:revenue",
        "fin:weighted_avg_shares_diluted",
    }  # -2.89 is not net income of -2,890,000


def test_text_stacked_quarter_and_year_columns_keep_their_spans_and_per_share_units() -> None:
    (table,) = tables.text_tables(
        "(In millions, except per share data) Three Months Ended September 28, "
        "Twelve Months Ended September 28, 2025 2024 "
        "2025 2024 "
        "Total revenues $ 11,270 $ 10,244 $ 44,284 $ 38,962 "
        "Net (loss) income per share: Basic $ (2.89) $ 2.62 $ 5.06 $ 9.09 "
        "Diluted $ (2.89) $ 2.59 $ 5.01 $ 8.97 "
        "Adjusted EBITDA 512.3 498.1 901.4 880.2 "
        "Shares used in computing net income per share: Basic 1,078 1,113 1,096 1,116 "
        "Diluted 1,078 1,129 1,105 1,130",
        fye_month=9,
    )
    revenue, basic, diluted, ebitda, _, shares = (cells for *_, cells in table.rows)
    assert [(c.months, c.value, c.scale) for c in revenue] == [
        (3, 11270.0, 1e6),
        (3, 10244.0, 1e6),
        (12, 44284.0, 1e6),
        (12, 38962.0, 1e6),
    ]
    assert [(c.months, c.value, c.scale) for c in diluted] == [
        (3, -2.89, 1.0),
        (3, 2.59, 1.0),
        (12, 5.01, 1.0),
        (12, 8.97, 1.0),
    ]
    assert {c.scale for c in basic} == {1.0}
    assert {c.scale for c in ebitda + shares} == {1e6}
    (table,) = tables.text_tables(
        "(In millions) Three Months Ended September 28, 2025 2024 Total revenues 11,270 10,244 "
        "Diluted (loss) earnings per share: Net income (2.89) 2.59",
        fye_month=9,
    )
    assert _release_metrics(table) == {"fin:revenue"}


@pytest.mark.parametrize(
    ("continuing", "discontinued"),
    [
        ("Continuing operations", "Discontinued operations"),
        ("(Loss) income from continuing operations", "Income from discontinued operations"),
        ("Loss from continuing operations", "Earnings from discontinued operations, net of tax"),
    ],
)
def test_per_share_parts_take_no_scale_and_only_net_income_takes_the_heading(
    continuing: str, discontinued: str
) -> None:
    """In text, "Continuing operations (2.91)" once hid the heading from the "Net income (2.89)"
    below it, which then read as a net income of -2,890,000."""
    heading = "Diluted (loss) earnings per share"
    rows = [
        ("Total revenues", "11,270", "10,244"),
        (continuing, "(2.91)", "2.55"),
        (discontinued, "0.02", "0.04"),
        ("Basic and diluted (1)", "(2.89)", "2.59"),
        ("Net income", "(2.89)", "2.59"),
    ]
    revenue, *parts = ("".join(f"<td>{text}</td>" for text in row) for row in rows)
    (from_html,) = tables.parse(
        "<p>(In millions)</p><table><tr><td></td><td>Three Months Ended September 28, 2025</td>"
        f"<td>Three Months Ended September 28, 2024</td></tr><tr>{revenue}</tr>"
        f"<tr><td>{heading}:</td></tr><tr>{'</tr><tr>'.join(parts)}</tr></table>",
        fye_month=9,
    )
    revenue, *parts = (" ".join(row) for row in rows)
    (from_text,) = tables.text_tables(
        "(In millions) Three Months Ended September 28, 2025 2024 "
        f"{revenue} {heading}: {' '.join(parts)}",
        fye_month=9,
    )
    for table in (from_html, from_text):
        assert [(cells[0].label, cells[0].value, cells[0].scale) for *_, cells in table.rows] == [
            ("Total revenues", 11270.0, 1e6),
            (continuing, -2.91, 1.0),
            (discontinued, 0.02, 1.0),
            ("Basic and diluted (1)", -2.89, 1.0),
            (f"{heading}: Net income", -2.89, 1.0),
        ]
        assert _release_metrics(table) == {"fin:revenue"}


@pytest.mark.parametrize(
    "lead",
    [
        "Diluted EPS 2.59 2.40",  # a row, not a heading
        "Reconciliation of net income to diluted earnings per share:",
    ],
)
def test_net_income_below_an_eps_row_or_in_a_reconciliation_is_money(lead: str) -> None:
    (table,) = tables.text_tables(
        f"(In millions) Three Months Ended September 28, 2025 2024 {lead} Net income 512.3 498.1",
        fye_month=9,
    )
    expected = (
        {"fin:net_income", "fin:eps_diluted"}
        if lead.startswith("Diluted EPS")
        else {"fin:net_income"}
    )
    assert _release_metrics(table) == expected


_ONE_UNIT_ROWS = pytest.mark.parametrize(
    ("figures", "label", "scale"),
    [
        (("1,234.5", "987.6"), "Net income", 1e6),  # the comma makes 987.6 money too
        (("3", "2.59"), "Basic earnings per share: Net income", 1.0),  # and 2.59 makes 3 an EPS
    ],
)


@_ONE_UNIT_ROWS
def test_html_net_income_row_below_an_eps_heading_has_one_unit(
    figures: tuple[str, str], label: str, scale: float
) -> None:
    (table,) = tables.parse(
        "<p>(In millions)</p><table><tr><td></td><td>Three Months Ended September 28, 2025</td>"
        "<td>Three Months Ended September 28, 2024</td></tr>"
        "<tr><td>Basic earnings per share:</td></tr>"
        f"<tr><td>Net income</td><td>{figures[0]}</td><td>{figures[1]}</td></tr></table>",
        fye_month=9,
    )
    assert [(c.raw, c.label, c.scale) for c in table.cells] == [
        (raw, label, scale) for raw in figures
    ]


@_ONE_UNIT_ROWS
def test_text_net_income_row_below_an_eps_heading_has_one_unit(
    figures: tuple[str, str], label: str, scale: float
) -> None:
    (table,) = tables.text_tables(
        "(In millions) Three Months Ended September 28, 2025 2024 "
        f"Basic earnings per share: Net income {' '.join(figures)}",
        fye_month=9,
    )
    assert [(c.raw, c.label, c.scale) for c in table.cells] == [
        (raw, label, scale) for raw in figures
    ]


def test_basic_and_diluted_rows_keep_the_label_a_sentence_quotes() -> None:
    """Basic and diluted are equal in a loss period, so the figure check needs the row's name."""
    (from_html,) = tables.parse(
        "<table><tr><td></td><td>Three Months Ended September 28, 2025</td></tr>"
        "<tr><td>Net loss per share:</td></tr>"
        "<tr><td>Basic</td><td>(2.89)</td></tr><tr><td>Diluted</td><td>(2.89)</td></tr>"
        "<tr><td>Net loss</td><td>(2.89)</td></tr></table>"
    )
    (from_text,) = tables.text_tables(
        "Three Months Ended September 28, 2025 2024 Net loss per share: Basic (2.89) (2.62) "
        "Diluted (2.89) (2.62) Net loss (2.89) (2.62)"
    )
    sentence = "Diluted loss per share was $2.89."
    (figure,) = artifacts.figures(sentence)
    support = artifacts._table_support  # pyright: ignore[reportPrivateUsage]
    for table in (from_html, from_text):
        assert [cells[0].label for *_, cells in table.rows] == [
            "Basic",
            "Diluted",
            "Net loss per share: Net loss",
        ]
        assert support(figure, [asdict(cell) for cell in table.cells], sentence) is None


@pytest.mark.parametrize("sales", ["Revenues $ 1,669,379 $ 1,760,666", "Revenues 8 6"])
def test_month_year_balance_sheet_just_below_an_income_statement_is_kept(sales: str) -> None:
    """The span of the statement above is not in the balance sheet's header run."""
    _, balance = tables.text_tables(
        f"(In thousands) Three Months Ended June 2026 2025 {sales} "
        "Condensed Consolidated Balance Sheets (In thousands) June 2026 March 2026 June 2025 "
        "ASSETS Inventories 1,899,470 1,371,274 2,135,478",
        fye_month=3,
    )
    assert [(c.period_end, c.instant, c.value) for c in balance.cells] == [
        ("2026-06-30", True, 1899470.0),
        ("2026-03-31", True, 1371274.0),
        ("2025-06-30", True, 2135478.0),
    ]


def test_month_year_header_run_under_a_span_is_refused_whole() -> None:
    """Read from its second month, the run put the June figure under March."""
    title = "Selected data of Acme Inc. and its subsidiaries for all of the segments and regions"
    columns = "shown here June 2026 March 2026 June 2025"
    assert tables.text_tables(f"Quarter Ended {title} {columns} Inventories 1,800 600 700") == []


def test_percent_changes_of_either_sign_are_not_shifted_labels() -> None:
    (growth,) = tables.text_tables(
        "Three months ended September 30 2025 2024 Revenue (5)% (3)% Cost of revenue 2% 4%"
    )
    assert [(label, [c.value for c in cells]) for label, _, cells in growth.rows] == [
        ("Revenue", [-5.0, -3.0]),
        ("Cost of revenue", [2.0, 4.0]),
    ]


@pytest.mark.parametrize(
    "scale",
    ["(In millions, except percentages)", "(In millions, except per share data)",
     "(in millions except %)", "(in millions)"],
)  # fmt: skip
def test_a_scale_with_an_exception_in_a_text_row_scales_that_row(scale: str) -> None:
    (table,) = tables.text_tables(
        f"Three Months Ended September 30, 2026 2025 {scale} Revenue 512.3 498.1 Stores open 40 38"
    )
    assert [(c.raw, c.scale) for c in table.cells] == [
        ("512.3", 1e6), ("498.1", 1e6), ("40", 1.0), ("38", 1.0),
    ]  # fmt: skip


def test_only_a_parenthetical_heading_scales_a_text_row() -> None:
    (table,) = tables.text_tables(
        "Three Months Ended September 30, 2026 2025 Sites in millions, except leased 512.3 498.1"
    )
    assert {c.scale for c in table.cells} == {1.0}


def _gold(*rows: tuple[str, str, str], heads: tuple[str, str] = ("2026", "2025")) -> str:
    body = "".join(f"<tr><td>{a}</td><td>{b}</td><td>{c}</td></tr>" for a, b, c in rows)
    return (
        "<html><body><table><tr><td></td><td colspan='2'>Three Months Ended September 30,</td></tr>"
        f"<tr><td></td><td>{heads[0]}</td><td>{heads[1]}</td></tr>{body}</table></body></html>"
    )


OUNCES = ("Gold ounces sold", "119,109", "110,110")
MILLIONS = ("Diversified revenue (millions)", "$ 45.2", "$ 41.0")


@pytest.mark.parametrize("rows", [(OUNCES, MILLIONS), (MILLIONS, OUNCES)])
def test_a_scale_in_one_rows_label_is_that_rows_alone(
    rows: tuple[tuple[str, str, str], ...],
) -> None:
    (table,) = tables.parse(_gold(
        *rows,
        ("Revenue per share (millions of shares)", "$ 0.45", "$ 0.41"),
        ("Diversified share of revenue (millions)", "12.5%", "11.0%"),
        ("Royalty interests", "104", "101"),
    ))  # fmt: skip
    assert table.scale is None
    scales = {label: {c.scale for c in cells} for label, _, cells in table.rows}
    assert scales == {
        "Gold ounces sold": {1.0},
        "Diversified revenue (millions)": {1e6},
        "Revenue per share (millions of shares)": {1.0},
        "Diversified share of revenue (millions)": {1.0},
        "Royalty interests": {1.0},
    }


def test_a_tables_own_scale_still_covers_every_row() -> None:
    """A heading row states the table's scale; a row label does not replace it."""
    (table,) = tables.parse(_gold(
        ("(in thousands)", "", ""), ("Revenue", "45,200", "41,000"),
        ("Cost of revenue", "5,200", "4,000"),
    ))  # fmt: skip
    assert table.scale == 1e3 and {c.scale for c in table.cells} == {1e3}


def _rows(*rows: tuple[str, ...]) -> tables.Table:
    body = "".join("<tr>" + "".join(f"<td>{t}</td>" for t in row) + "</tr>" for row in rows)
    (table,) = tables.parse(f"<html><body><table>{body}</table></body></html>")
    return table


def _scales(table: tables.Table) -> dict[str, set[float]]:
    return {label: {c.scale for c in cells} for label, _, cells in table.rows}


@pytest.mark.parametrize("label", ["(in millions)", "US$ millions"])
@pytest.mark.parametrize(
    "cells",
    [
        ("2026", "(1)", "2025"),  # a footnote mark
        ("1", "2"),  # column numbers
        ("Sept", "30,", "2026"),  # a date split over cells
        ("Sept.", "30", "2026"),
    ],
)
def test_a_heading_row_with_stray_numbers_still_states_the_tables_scale(
    label: str, cells: tuple[str, ...]
) -> None:
    blank = ("",) * (len(cells) - 2)
    table = _rows(
        (label, *cells),
        ("Revenue", "512.3", *blank, "498.1"),
        ("Cost of revenue", "201.4", *blank, "199.9"),
    )
    scales = _scales(table)
    assert table.scale == 1e6
    assert scales["Revenue"] == scales["Cost of revenue"] == {1e6}


@pytest.mark.parametrize(
    "scale",
    ["(in millions)", "(In millions, except per share data)", "(in millions, except %)",
     "($ in millions, except per share data)", "(Millions, except per share amounts)"],
)  # fmt: skip
def test_a_scale_that_opens_the_first_rows_label_is_the_tables(scale: str) -> None:
    table = _rows(
        ("", "2026", "2025"),
        (f"{scale} Revenue", "512.3", "498.1"),
        ("Net income", "88.1", "80.2"),
        ("Diluted earnings per share", "1.42", "1.31"),
    )
    assert table.scale == 1e6
    assert _scales(table) == {
        f"{scale} Revenue": {1e6}, "Net income": {1e6}, "Diluted earnings per share": {1.0},
    }  # fmt: skip


@pytest.mark.parametrize(
    "label", ["Diversified revenue (millions)", "Gain on investments in associates (millions)"]
)
def test_a_unit_suffix_beside_ounces_scales_its_own_row_only(label: str) -> None:
    """The "in" of "Gain" or "investments in" is not "in millions"."""
    table = _rows(
        ("", "2026", "2025"),
        (label, "$ 45.2", "$ 41.0"),
        ("Gold ounces sold (oz)", "119,109", "110,110"),
        ("Silver ounces sold (oz)", "9,109", "8,110"),
    )
    assert table.scale is None
    assert _scales(table) == {
        label: {1e6}, "Gold ounces sold (oz)": {1.0}, "Silver ounces sold (oz)": {1.0},
    }  # fmt: skip


def test_an_eps_note_that_states_its_scale_on_the_share_count_keeps_it() -> None:
    table = _rows(
        ("", "2026", "2025"),
        ("Net income", "$ 45,200", "$ 41,000"),
        ("Weighted average shares outstanding (in thousands)", "120,500", "118,200"),
        ("Diluted earnings per share", "$ 0.38", "$ 0.35"),
    )
    assert table.scale == 1e3
    assert _scales(table) == {
        "Net income": {1e3},
        "Weighted average shares outstanding (in thousands)": {1e3},
        "Diluted earnings per share": {1.0},
    }


def _pages(*parts: str) -> list[tables.Table]:
    """Each part is a table of ``a | b`` rows split by ``;``, or a paragraph without a bar."""
    body = ""
    for part in parts:
        if "|" not in part:
            body += f"<p>{part}</p>"
            continue
        rows = (row.split("|") for row in part.split(";"))
        body += "<table>" + "".join(
            "<tr>" + "".join(f"<td>{cell.strip()}</td>" for cell in row) + "</tr>" for row in rows
        ) + "</table>"  # fmt: skip
    return tables.parse(f"<html><body>{body}</body></html>")


QUARTERS = "| Three Months Ended September 30, 2026 | Three Months Ended September 30, 2025"


def test_a_table_without_a_figure_is_the_title_of_the_next_one() -> None:
    title = "BALANCE SHEETS | ; (In Thousands of New Taiwan Dollars) |"
    first, second = _pages(
        title, f"{QUARTERS}; Cash | 3,134,218 | 3,035,637", f"{QUARTERS}; Stores | 1,204 | 1,180"
    )
    assert (first.scale, {c.scale for c in first.cells}) == (1e3, {1e3})
    assert second.scale is None  # a title speaks for one table
    (after_trades,) = _pages(
        "Contract (US$ in Thousands) | Maturity; US$16,100 | September",
        f"{QUARTERS}; Cash | 3,134,218 | 3,035,637",
    )
    assert after_trades.scale is None and after_trades.currency is None


def test_a_standing_scale_holds_for_money_in_later_tables() -> None:
    first, second = _pages(
        "(All amounts in thousands of U.S. Dollars except share data or as otherwise indicated)",
        f"{QUARTERS}; Revenue | 398,049 | 282,483",
        "Note 7",
        f"{QUARTERS}; Salaries | 23,080 | 20,111; Number of employees | 1,204 | 1,180;"
        "Exercise price | 3.73 | 3.53",
    )
    assert first.scale == second.scale == 1e3
    assert _scales(second) == {
        "Salaries": {1e3}, "Number of employees": {1.0}, "Exercise price": {1.0},
    }  # fmt: skip


@pytest.mark.parametrize(
    ("said", "raw", "scale"),
    [
        ("In millions, except share amounts which are reflected in thousands", "2,050,324", 1e3),
        ("in thousands, except share and per share amounts", "201,860,245", 1.0),
        ("in thousands, except share data", "207,789", 1e3),  # loosely said: printed in thousands
        ("in thousands, except per share amounts", "207,789", 1e3),
    ],
)
def test_a_share_count_takes_the_scale_its_statement_gives_it(
    said: str, raw: str, scale: float
) -> None:
    (table,) = _pages(f"Operations ({said})", f"{QUARTERS}; Revenue | 9,120 | 8,001;"
                      f"Diluted weighted average shares | {raw} | {raw}")  # fmt: skip
    assert _scales(table)["Diluted weighted average shares"] == {scale}
    assert _scales(table)["Revenue"] == {1e6 if "millions" in said else 1e3}


def test_a_measure_the_scale_excepts_by_name_is_not_scaled() -> None:
    (table,) = _pages(
        "Metrics (in millions, except percentages and ARPU)",
        f"{QUARTERS}; Revenue | 895.0 | 585.0; ARPU: Global | 6.87 | 5.04",
    )
    assert _scales(table) == {"Revenue": {1e6}, "ARPU: Global": {1.0}}


def test_an_unstated_scale_is_settled_in_the_cells_themselves() -> None:
    _, second = _pages(
        "Results (in millions)", f"{QUARTERS}; Revenue | 8,893 | 9,008",
        "Reconciliation", f"{QUARTERS}; Revenue | 8,893 | 9,008; Adjusted revenue | 9,793 | 9,008",
    )  # fmt: skip
    assert second.scale == 1e6 and {c.scale for c in second.cells} == {1e6}


def test_eps_and_a_share_count_under_one_label_do_not_contradict_each_other() -> None:
    (table,) = _pages(
        "Results (in millions, except per share data)",
        f"{QUARTERS}; Revenue | 41,434 | 30,983; EARNINGS PER SHARE: | ; Diluted | 3.14 | 3.11;"
        "WEIGHTED AVERAGE SHARES: | ; Diluted | 3,046 | 2,916",
    )
    assert table.scale == 1e6


def test_a_column_headed_by_a_percent_sign_holds_percentages() -> None:
    table = _rows(
        ("", "Three Months Ended September 30, 2026", ""),
        ("", "Amount", "%"),
        ("GROSS PROFIT (in thousands)", "860,310", "68"),
    )
    assert [(c.raw, c.percent, c.scale) for c in table.cells] == [
        ("860,310", False, 1e3), ("68", True, 1.0),
    ]  # fmt: skip


def test_a_note_number_beside_its_own_amount_is_no_contradiction() -> None:
    table = _rows(
        ("(in thousands)", "Notes", "Three Months Ended September 30, 2026"),
        ("Share-based payments", "9", "9,160"),
        ("Revenue", "", "398,049"),
    )
    assert table.scale == 1e3


def test_the_same_digits_under_two_scales_leave_neither_table_a_scale() -> None:
    row = f"{QUARTERS}; Revenue | 6,798 | 5,862"
    found = _pages("Results (in millions)", row, "Summary (in thousands)", row)
    assert [table.scale for table in found] == [None, None]
