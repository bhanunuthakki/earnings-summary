"""Table-header period inheritance, HTML structure edge cases, and European formats (pure)."""

from __future__ import annotations

import pytest

from kernel import extract, release, tables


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
