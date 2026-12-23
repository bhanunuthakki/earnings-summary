"""Release tables to cells and reported facts (pure; no network)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from kernel import acquire, calc, extract, facts, loop, release, segments, tables
from kernel.store import KernelStore

STATEMENT = """<html><body><p>Consolidated Statements of Operations (in millions, except per share)</p>
<table>
<tr><td></td><td colspan="5">Three Months Ended September 30,</td><td></td>
    <td colspan="5">Nine Months Ended September 30,</td></tr>
<tr><td></td><td colspan="2">2025</td><td></td><td colspan="2">2026</td><td></td>
    <td colspan="2">2025</td><td></td><td colspan="2">2026</td></tr>
<tr><td>Total net sales</td><td>$</td><td>180,169</td><td></td><td>$</td><td>200,100</td><td></td>
    <td>$</td><td>500,000</td><td></td><td>$</td><td>584,069</td></tr>
<tr><td>Operating income</td><td>$</td><td>17,422</td><td></td><td>$</td><td>(1,234)</td><td></td>
    <td></td><td>40,000</td><td></td><td></td><td>50,000</td></tr>
<tr><td>North America</td></tr>
<tr><td>Net sales</td><td></td><td>106,267</td><td></td><td></td><td>112,852</td><td></td>
    <td></td><td>1</td><td></td><td></td><td>2</td></tr>
</table>
<p>Fourth quarter guidance</p>
<table><tr><td></td><td>Fourth Quarter 2026 Guidance Year/Year Growth (%)</td></tr>
<tr><td>Total net sales</td><td>12%</td></tr></table>
</body></html>"""

FLAT = (
    "Summary of Consolidated Other Performance Metrics Q3'26 Q2'26 % FXN QoQ Q3'25 % FXN YoY "
    "Risk Adjusted NIM 12.1% 12.4% -0.3 p.p 10.8% 1.3 p.p ROE 32% 33% -1.2 p.p 31% 0.5 p.p "
    "Accounting P&L (in $ millions) - Three-month period ended Q3'26 Q3'25 "
    "Total revenue 5,820.4 4,172.7 Net income (loss) for the period 1,091.6 782.7 "
    "Reconciliation Q3'26 Total Revenue 5,820.4 438.2 6,258.5"
)


def test_html_table_lines_numbers_up_with_spanned_headers() -> None:
    parsed = tables.parse(STATEMENT)
    assert len(parsed) == 2
    cells = {(c.label, c.period_end, c.months): c for c in parsed[0].cells}
    sales = cells[("Total net sales", "2026-09-30", 3)]
    assert sales.value == 200_100 and sales.scale == 1e6 and sales.raw == "200,100"
    assert cells[("Operating income", "2026-09-30", 3)].value == -1234
    assert cells[("Net sales", "2026-09-30", 3)].section == "North America"
    assert all(c.forecast and c.change for c in parsed[1].cells)
    assert "Total net sales | " in parsed[0].text()


def test_flattened_text_tables_read_quarter_columns_and_stop_at_a_wider_row() -> None:
    parsed = tables.text_tables(FLAT)
    first = {(c.label, c.header): c for c in parsed[0].cells}
    assert first[("ROE", "Q3'26")].value == 32 and first[("ROE", "Q3'26")].percent
    assert first[("ROE", "Q2'26")].period_end == "2026-06-30"
    assert first[("ROE", "YoY change")].change
    revenue = [c for c in parsed[1].cells if c.label == "Total revenue"]
    assert [c.value * c.scale for c in revenue] == [5_820_400_000.0, 4_172_700_000.0]
    assert not any(
        c.label == "Total Revenue" for c in parsed[1].cells
    )  # three numbers, two columns


@pytest.mark.parametrize(
    ("header", "months", "end"),
    [
        ("Three Months Ended September 30, 2026", 3, "2026-09-30"),
        ("3Q26 Amount", 3, "2026-09-30"),
        ("Q2 2026", 3, "2026-06-30"),
        ("9M 2026", 9, "2026-09-30"),
        ("Third Quarter 2026 GAAP Results Amount", 3, "2026-09-30"),
        ("Year Ended December 31, 2025", 12, "2025-12-31"),
    ],
)
def test_period_headers(header: str, months: int, end: str) -> None:
    assert tables.period(header, 12) == tables.Period(months, end, False)


def test_mapped_rows_become_reported_facts_and_conflicts_stay_candidates() -> None:
    parsed = tables.parse(STATEMENT)
    rows = release.facts_from_tables(
        parsed,
        [10, 11],
        ticker="AMZN",
        issuer_id=1,
        document_id=2,
        captured_at="2026-10-30T00:00:00+00:00",
        fye_month=12,
    )
    got = {(r["metric_key"], r["period_end"], r["period_type"]): r for r in rows}
    revenue = got[("fin:revenue", "2026-09-30", "Q3")]
    assert revenue["value"] == 200_100_000_000 and revenue["status"] == "admitted"
    assert json.loads(revenue["locator_json"])["row"] == 2 and revenue["passage_id"] == 10
    assert got[("fin:revenue", "2026-09-30", "9M")]["value"] == 584_069_000_000
    assert got[("kpi:AMZN:na_net_sales", "2026-09-30", "Q3")]["value"] == 112_852_000_000
    assert not any(r["period_end"] == "2026-12-31" for r in rows)  # guidance is never a fact


def test_a_lender_s_segment_revenue_is_not_its_total() -> None:
    page = """<p>SoFi segment results ($ in thousands)</p><table>
    <tr><td></td><td>Quarter Ended September 30, 2026</td><td>Quarter Ended June 30, 2026</td></tr>
    <tr><td>Lending</td><td></td><td></td></tr>
    <tr><td>Total net revenue</td><td>821,345</td><td>724,798</td></tr>
    <tr><td>Consolidated \u2013 GAAP</td><td></td><td></td></tr>
    <tr><td>Total net revenue</td><td>1,385,099</td><td>1,218,676</td></tr></table>"""

    def revenue(ticker: str) -> list[float]:
        rows = release.facts_from_tables(
            tables.parse(page), [10], ticker=ticker, issuer_id=1, document_id=2,
            captured_at="2026-10-27T00:00:00+00:00", fye_month=12,
        )  # fmt: skip
        return [r["value"] for r in rows if r["metric_key"] == "fin:revenue"]

    assert revenue("SOFI") == [1_385_099_000.0, 1_218_676_000.0]


def test_release_extract_keeps_both_release_and_later_xbrl(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    got = acquire.store_bytes(
        store,
        ticker="AMZN",
        source="sec_edgar",
        kind="sec_earnings_filing",
        url="https://www.sec.gov/x/ex991.htm",
        content=STATEMENT.encode(),
        period_end="2026-09-30",
        filed_at="2026-10-29T20:05:00+00:00",
        accession="0001-26-000001",
    )
    assert got.document_id is not None
    done = extract.document(store, got.document_id)
    assert done.status == "extracted" and done.facts >= 4
    kinds = {p["kind"] for p in store.passages(document_id=got.document_id)}
    assert kinds == {"document_text", "table"}
    text = " ".join(
        str(p["text"]) for p in store.passages(document_id=got.document_id) if p["kind"] != "table"
    )
    assert "180,169" not in text  # the figure table left the page text
    store.commit()
    found = facts.get(store, "AMZN", ["fin:revenue"], periods=["2026-09-30"], period_type="Q3")
    assert found.facts[0].value == 200_100_000_000 and found.facts[0].agreement == "single"
    store.close()


def test_derived_quarter_from_year_to_date_across_releases(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    issuer = store.ensure_issuer("ACME")
    store.ensure_metrics(
        [{"key": "fin:net_cash_from_operating", "family": "financial", "label": "ocf"}]
    )
    base = {
        "issuer_id": issuer,
        "metric_key": "fin:net_cash_from_operating",
        "kind": "reported",
        "unit": "USD",
        "extractor": release.EXTRACTOR,
        "status": "admitted",
        "raw_value_text": "x",
        "captured_at": "2026-10-30",
    }
    store.insert_rows(
        "facts",
        [
            {**base, "period_end": "2026-06-30", "period_type": "6M", "value": 50.0},
            {**base, "period_end": "2026-09-30", "period_type": "9M", "value": 80.0},
        ],
    )
    assert release.derive_quarters(store, issuer, 12) == 1
    assert release.derive_quarters(store, issuer, 12) == 0
    store.commit()
    found = facts.get(store, "ACME", ["fin:net_cash_from_operating"], periods=["2026-09-30"])
    quarter = found.one("fin:net_cash_from_operating", "2026-09-30", "Q3")
    assert quarter is not None and quarter.value == 30.0 and quarter.kind == "derived"
    store.close()


def test_a_semi_annual_reporter_s_second_half_is_the_year_less_the_interim(
    tmp_path: Path,
) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    hk, acme = store.ensure_issuer("1548.HK"), store.ensure_issuer("ACME")
    store.ensure_metrics(
        [
            {"key": "fin:revenue", "family": "financial", "label": "revenue"},
            {"key": "fin:net_income", "family": "financial", "label": "net income"},
        ]
    )

    def fact(issuer: int, metric: str, end: str, kind: str, value: float) -> dict[str, object]:
        return {
            "issuer_id": issuer, "metric_key": metric, "period_end": end, "period_type": kind,
            "value": value, "dims_json": "{}", "kind": "reported", "unit": "USD",
            "currency": "USD", "extractor": release.EXTRACTOR, "status": "admitted",
            "raw_value_text": f"{value:g}", "captured_at": "2027-03-20",
        }  # fmt: skip

    store.insert_rows(
        "facts",
        [
            fact(hk, "fin:revenue", "2025-06-30", "6M", 200.0),
            fact(hk, "fin:revenue", "2025-12-31", "FY", 450.0),
            fact(hk, "fin:revenue", "2026-06-30", "6M", 240.0),
            fact(hk, "fin:revenue", "2026-12-31", "FY", 540.0),
            # a quarterly reporter: nine months on file, or the fourth quarter itself
            fact(acme, "fin:revenue", "2026-06-30", "6M", 50.0),
            fact(acme, "fin:revenue", "2026-09-30", "9M", 80.0),
            fact(acme, "fin:revenue", "2026-12-31", "FY", 120.0),
            fact(acme, "fin:net_income", "2026-06-30", "6M", 5.0),
            fact(acme, "fin:net_income", "2026-12-31", "Q4", 4.0),
            fact(acme, "fin:net_income", "2026-12-31", "FY", 12.0),
        ],
    )
    assert release.derive_quarters(store, hk, 12) == 2
    assert release.derive_quarters(store, hk, 12) == 0  # stored once
    assert release.derive_quarters(store, acme, 12) == 2  # Q3 and Q4 revenue, no half
    store.commit()
    found = facts.get(store, "1548.HK", ["fin:revenue"], periods=["2026-12-31"])
    half = found.one("fin:revenue", "2026-12-31", "H2")
    assert half is not None and (half.value, half.kind) == (300.0, "derived")
    assert half.formula_id == release.HALF_FORMULA and len(json.loads(half.inputs or "[]")) == 2
    growth = calc.derive(store, "1548.HK", "revenue_yoy@1", "2026-12-31", "H2")
    assert not isinstance(growth, calc.Failure) and growth[1].value == pytest.approx(20.0)
    quarters = facts.get(store, "ACME", ["fin:revenue", "fin:net_income"]).facts
    assert {f.period_type for f in quarters} == {"6M", "9M", "FY", "Q3", "Q4"}
    # a readout of either half compares it with the half before and the year before
    shown = loop.evidence(store, "1548.HK", "2026-12-31", unpriced=True)["facts"]
    lines = {(r["period_end"], r["period_type"]) for r in shown if r["metric"] == "fin:revenue"}
    assert lines == {("2026-12-31", "H2"), ("2026-06-30", "6M"), ("2025-12-31", "H2")}
    assert all(r["period_type"] != "6M" for r in loop.evidence(store, "ACME", "2026-09-30",
               unpriced=True)["facts"])  # fmt: skip
    store.close()


def test_text_header_with_quarter_and_year_spans() -> None:
    text = (
        "Consolidated Statements of Operations (In millions) Three Months Ended December 31, "
        "Year Ended December 31, 2026 2025 2026 2025 Total revenues 6,349 5,471 26,917 23,739 "
        "Net income 1,000 900 5,000 4,000"
    )
    (table,) = tables.text_tables(text, fye_month=12)
    revenue = [c for c in table.cells if c.label == "Total revenues"]
    assert [(c.months, c.period_end, c.value) for c in revenue] == [
        (3, "2026-12-31", 6349.0),
        (3, "2025-12-31", 5471.0),
        (12, "2026-12-31", 26917.0),
        (12, "2025-12-31", 23739.0),
    ]


def test_unscaled_table_with_a_clashing_row_reads_no_money() -> None:
    stated = tables.text_tables(
        "(In millions) Three Months Ended June 30, 2025 2024 Total revenues 6,798 5,862 "
        "Net income 1,000 900",
        fye_month=12,
    )
    stat = tables.text_tables(
        "Statistics 2Q25 1Q25 Total revenues 6.8 4.8 Net income 1,000 333", fye_month=12
    )
    assert release.table_scales([*stated, *stat])[1] is None


def test_a_table_a_thousandfold_off_is_not_read() -> None:
    statement = tables.text_tables(
        "(In millions) Three Months Ended June 30, 2025 2024 Total revenues 6,798 5,862 "
        "Net income 1,000 900",
        fye_month=12,
    )
    stats = tables.text_tables(
        "Room nights (in millions) 2Q24 2Q25 Total Revenues 5.9 6.8 Room Nights 287 309",
        fye_month=12,
    )
    assert release.table_scales([*statement, *stats]) == [1e6, None]


@pytest.mark.parametrize(
    ("header", "months", "end"),
    [
        # legacy: tests/test_period_axis.py (parse_period_label cases)
        ("6 Months Ended June 30, 2025", 6, "2025-06-30"),
        ("Three Months Ended March 31, 2025", 3, "2025-03-31"),
        ("Nine Months Ended September 30, 2025", 9, "2025-09-30"),
        ("June 30, 2025", None, "2025-06-30"),
        # legacy: period_axis._DURATION_RX / _DURATION_WEEK_RX / DATE_FORMATS
        ("Three-month period ended 09/30/2026", 3, "2026-09-30"),
        ("13 Weeks Ended November 2, 2025", 3, "2025-11-02"),
        ("Fifty-two weeks ended February 1, 2026", 12, "2026-02-01"),
        ("2026-09-30", None, "2026-09-30"),
    ],
)
def test_period_headers_match_legacy_period_axis(header: str, months: int | None, end: str) -> None:
    found = tables.period(header, 12)
    assert (found.months, found.end) == (months, end)


def test_ifrs_header_on_two_rows() -> None:
    html = (
        "<table><tr><td></td><td colspan=2>Three-month period ended</td>"
        "<td colspan=2>Nine-month period ended</td></tr>"
        "<tr><td>Note</td><td>09/30/2026</td><td>09/30/2025</td><td>09/30/2026</td>"
        "<td>09/30/2025</td></tr>"
        "<tr><td>Total revenue</td><td>5,820,364</td><td>4,172,716</td><td>16,301,539</td>"
        "<td>11,088,875</td></tr></table>"
    )
    (table,) = tables.parse(html)
    assert [(c.months, c.period_end) for c in table.cells] == [
        (3, "2026-09-30"),
        (3, "2025-09-30"),
        (9, "2026-09-30"),
        (9, "2025-09-30"),
    ]


ARR = """<html><body><p>Acme announces results. Acme had 1,204 customers with Subscription ARR of
$100,000 or more, up 23% year-over-year.</p><p>Subscription ARR Contribution Margin (in thousands)</p>
<table>
<tr><td></td><td colspan="2">Twelve Months Ended September 30,</td></tr>
<tr><td></td><td>2026</td><td>2025</td></tr>
<tr><td>Subscription ARR</td><td>$ 1,660,903</td><td>$ 1,252,423</td></tr>
<tr><td>Total revenue</td><td>$ 900,000</td><td>$ 700,000</td></tr>
</table></body></html>"""


def test_a_kept_release_is_read_again_for_lines_added_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stock stated in a trailing-twelve-months column (``at_end``) is the value at that
    quarter's end. A line added after a release was extracted reaches it through
    ``reread_release``, which adds only metrics the document has none of."""
    lines: dict[str, list[release.Line]] = {"*": [], "ACME": [], "ACME:prose": []}
    monkeypatch.setattr(release, "_lines", lambda: lines)
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    got = acquire.store_bytes(
        store, ticker="ACME", source="issuer", kind="sec_earnings_filing",
        url="https://example.com/ex99.htm", content=ARR.encode(), period_end="2026-09-30",
    )  # fmt: skip
    assert got.document_id is not None
    assert extract.document(store, got.document_id).facts == 0
    lines["ACME"] = [
        release.Line(
            "kpi:ACME:arr", "currency", label=re.compile("(?:subscription arr)$"), at_end=True
        )
    ]
    growth_text = r"Subscription ARR of \$100,000 or more, up (?P<value>\d+)% year-over-year"
    lines["ACME:prose"] = [
        release.Line("kpi:ACME:big_growth", "percent", pattern=re.compile(growth_text))
    ]
    assert extract.reread_release(store, got.document_id) == 3
    assert extract.reread_release(store, got.document_id) == 0  # nothing twice
    store.commit()
    arr = calc.series(store, "ACME", "kpi:ACME:arr")
    assert {key: fact.value for key, fact in arr.items()} == {
        ("2026-09-30", "Q3"): 1_660_903_000.0,
        ("2025-09-30", "Q3"): 1_252_423_000.0,
    }
    (growth,) = calc.series(store, "ACME", "kpi:ACME:big_growth").values()
    assert (growth.period_end, growth.value) == ("2026-09-30", 23.0)
    store.close()


def test_reread_release_backfills_tables_when_none_were_kept_and_guards_shifted_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A release originally extracted with zero kept table passages gains its newly parsed table
    passages (indexed in FTS) and missing table facts on ``reread_release``, stays idempotent,
    and still aborts if an existing kept table's text shifts at its index."""
    from kernel import tables

    lines: dict[str, list[release.Line]] = {
        "*": [],
        "ACME": [
            release.Line(
                "kpi:ACME:arr", "currency", label=re.compile("(?:subscription arr)$"), at_end=True
            )
        ],
        "ACME:prose": [],
    }
    monkeypatch.setattr(release, "_lines", lambda: lines)
    real_parse = tables.parse

    def _empty_tables(*_args: object, **_kwargs: object) -> list[tables.Table]:
        return []

    # Simulate an older extraction run where tables.parse recognized zero tables.
    monkeypatch.setattr(tables, "parse", _empty_tables)
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    got = acquire.store_bytes(
        store, ticker="ACME", source="issuer", kind="sec_earnings_filing",
        url="https://example.com/ex99.htm", content=ARR.encode(), period_end="2026-09-30",
    )  # fmt: skip
    assert got.document_id is not None
    assert extract.document(store, got.document_id).facts == 0
    assert [p for p in store.passages(document_id=got.document_id) if p["kind"] == "table"] == []

    # Restore current tables.parse: reread_release inserts the missing table passage and facts.
    monkeypatch.setattr(tables, "parse", real_parse)
    assert extract.reread_release(store, got.document_id) == 2
    assert extract.reread_release(store, got.document_id) == 0  # idempotent
    store.commit()
    table_passages = [
        p for p in store.passages(document_id=got.document_id) if p["kind"] == "table"
    ]
    assert len(table_passages) == 1
    assert store.search_passages('"Subscription ARR"')  # newly inserted table passage is in FTS
    arr = calc.series(store, "ACME", "kpi:ACME:arr")
    assert {key: fact.value for key, fact in arr.items()} == {
        ("2026-09-30", "Q3"): 1_660_903_000.0,
        ("2025-09-30", "Q3"): 1_252_423_000.0,
    }

    # Citation safety: if a previously kept table changes text at its index, reread adds nothing.
    store.begin()
    store.conn.execute(
        "UPDATE passages SET text = 'mutated' WHERE id = ?", (int(table_passages[0]["id"]),)
    )
    lines["ACME"].append(
        release.Line("fin:revenue", "currency", label=re.compile("^total revenue$"), at_end=True)
    )
    assert extract.reread_release(store, got.document_id) == 0
    store.commit()
    store.close()


def test_a_formula_reads_one_member_of_a_dimensioned_series(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    store.insert_rows("issuers", [{"id": 1, "ticker": "ACME"}])
    store.ensure_metrics(segments.METRIC_ROWS)
    store.insert_rows(
        "facts",
        [
            {"issuer_id": 1, "metric_key": "segment:revenue", "period_end": end,
             "period_type": "Q3", "dims_json": dims, "value": value, "unit": "USD",
             "kind": "reported", "status": "admitted"}
            for end, dims, value in [
                ("2026-09-30", '{"product": "Subscription"}', 120.0),
                ("2025-09-30", '{"product": "Subscription"}', 100.0),
                ("2026-09-30", '{"product": "Services"}', 50.0),
                ("2026-09-30", "{}", 170.0),
            ]
        ],
    )  # fmt: skip
    store.commit()
    assert calc.member("segment:revenue[product=Subscription]") == (
        "segment:revenue",
        '{"product": "Subscription"}',
    )
    member = calc.series(store, "ACME", "segment:revenue[product=Subscription]")
    assert sorted(fact.value or 0.0 for fact in member.values()) == [100.0, 120.0]
    got = calc.run(
        "yoy@1:segment:revenue[product=Subscription]",
        [member],
        "2026-09-30",
        "Q3",
    )
    assert not isinstance(got, calc.Failure) and got.value == pytest.approx(20.0)
    store.close()


def test_a_labelled_quarter_takes_the_dated_end_of_a_52_53_week_filer() -> None:
    """``Q3 26`` alone places the quarter at a month end; the same release's dated column wins."""
    html = (
        "<html><body><p>(in millions)</p><table>"
        "<tr><td></td><td>Q3 26</td><td>Q3 25</td></tr>"
        "<tr><td>Net revenue</td><td>29,591</td><td>15,952</td></tr></table>"
        "<table>"
        "<tr><td></td><td>Fiscal Quarter Ended August 2, 2026</td>"
        "<td>Fiscal Quarter Ended August 3, 2025</td></tr>"
        "<tr><td>Net revenue</td><td>29,591</td><td>15,952</td></tr></table></body></html>"
    )
    rows = release.facts_from_tables(
        tables.parse(html, fye_month=10),
        [1, 2],
        ticker="ZZZ",
        issuer_id=1,
        document_id=1,
        captured_at="2026-09-02T00:00:00+00:00",
        fye_month=10,
    )
    ends = {(r["period_end"], r["period_type"]) for r in rows if r["metric_key"] == "fin:revenue"}
    assert ends == {("2026-08-02", "Q3"), ("2025-08-03", "Q3")}
