"""Release tables to cells and reported facts (pure; no network)."""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

import pytest

from kernel import __main__ as cli
from kernel import (
    acquire,
    calc,
    commitments,
    extract,
    facts,
    issuers,
    loop,
    release,
    segments,
    tables,
)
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


@pytest.mark.usefixtures("semiannual_issuer")
def test_a_semi_annual_reporter_s_second_half_is_the_year_less_the_interim(
    tmp_path: Path,
) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    hk, acme = store.ensure_issuer("9999.HK"), store.ensure_issuer("ACME")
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
    found = facts.get(store, "9999.HK", ["fin:revenue"], periods=["2026-12-31"])
    half = found.one("fin:revenue", "2026-12-31", "H2")
    assert half is not None and (half.value, half.kind) == (300.0, "derived")
    assert half.formula_id == release.HALF_FORMULA and len(json.loads(half.inputs or "[]")) == 2
    growth = calc.derive(store, "9999.HK", "revenue_yoy@1", "2026-12-31", "H2")
    assert not isinstance(growth, calc.Failure) and growth[1].value == pytest.approx(20.0)
    quarters = facts.get(store, "ACME", ["fin:revenue", "fin:net_income"]).facts
    assert {f.period_type for f in quarters} == {"6M", "9M", "FY", "Q3", "Q4"}
    # a readout of either half compares it with the half before and the year before
    shown = loop.evidence(store, "9999.HK", "2026-12-31", unpriced=True)["facts"]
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
    assert tables.settle([*stated, *stat])[1].scale is None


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
    assert [t.scale for t in tables.settle([*statement, *stats])] == [1e6, None]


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


# --- admission: a figure that cannot be a reported result stays a candidate ------------------


def _page(title: str, header: str, *rows: str, unit: str = "in thousands") -> str:
    body = "".join(
        "<tr>" + "".join(f"<td>{cell.strip()}</td>" for cell in row.split("|")) + "</tr>"
        for row in (f"|{header}", *rows)
    )
    return f"<html><body><p>{title} ({unit})</p><table>{body}</table></body></html>"


def _admission(
    page: str,
    *,
    filed_at: str | None = None,
    known: tuple[release.Figure, ...] = (),
    fye_month: int = 12,
) -> dict[tuple[str, str, str], list[tuple[float, str, str | None]]]:
    parsed = tables.parse(page, fye_month=fye_month)
    rows = release.facts_from_tables(
        parsed, list(range(1, len(parsed) + 1)), ticker="ZZZ", issuer_id=1, document_id=1,
        captured_at="2026-12-08T00:00:00+00:00", fye_month=fye_month, filed_at=filed_at,
        known=known,
    )  # fmt: skip
    out: dict[tuple[str, str, str], list[tuple[float, str, str | None]]] = {}
    for r in rows:
        key = (str(r["metric_key"]), str(r["period_end"]), str(r["period_type"]))
        out.setdefault(key, []).append((r["value"], r["status"], r["reason_code"]))
    return out


FUTURE = ("candidate", "period_after_filing_date")


def test_guidance_for_a_period_after_the_filing_date_is_not_a_result() -> None:
    """SNPS: a quarter that ends 54 days after filing. TDG: a whole future fiscal year."""
    quarter = _page(
        "Financial Targets",
        "Range for Three Months Ending January 31, 2027",
        "Revenue | 2,825",
        unit="in millions",
    )
    got = _admission(quarter, filed_at="2026-12-08T21:05:00+00:00", fye_month=10)
    assert got == {("fin:revenue", "2027-01-31", "Q1"): [(2_825e6, *FUTURE)]}
    year = _page(
        "Reconciliation of net income",
        "Fiscal Year Ended September 30, 2027 | Fiscal Year Ended September 30, 2026",
        "Net income | 2,466 | 2,107",
        unit="in millions",
    )
    got = _admission(year, filed_at="2026-11-12", fye_month=9)
    assert got[("fin:net_income", "2027-09-30", "FY")] == [(2_466e6, *FUTURE)]
    assert got[("fin:net_income", "2026-09-30", "FY")] == [(2_107e6, "admitted", None)]


def test_a_period_is_checked_against_today_when_the_filing_date_is_unknown() -> None:
    page = _page("Results", "Three Months Ended March 31, 2099", "Revenue | 10")
    assert _admission(page) == {("fin:revenue", "2099-03-31", "Q1"): [(10e3, *FUTURE)]}
    page = _page("Results", "Three Months Ended March 31, 2026", "Revenue | 10")
    (row,) = _admission(page, filed_at="2026-03-31")[("fin:revenue", "2026-03-31", "Q1")]
    assert row == (10e3, "admitted", None)  # filed on the day the quarter ended


def test_prose_about_a_period_after_the_filing_date_is_a_candidate() -> None:
    def status(filed_at: str) -> list[tuple[str, str | None]]:
        rows = release.facts_from_prose(
            [(1, "AI semiconductor revenue of $22.3 billion increased 245% year-over-year.")],
            ticker="AVGO", issuer_id=1, document_id=1, captured_at="2026-12-11",
            period_end="2026-11-01", fye_month=10, filed_at=filed_at,
        )  # fmt: skip
        return [(r["status"], r["reason_code"]) for r in rows]

    assert status("2026-12-11") == [("admitted", None)]
    assert status("2026-09-10") == [FUTURE]


def test_negative_revenue_is_a_candidate_and_leaves_the_place_to_a_later_row() -> None:
    """DLO: the revenue label took the cost of revenue from the next line."""
    page = _page(
        "Statement of profit or loss",
        "Three Months Ended September 30, 2025",
        "Revenue | (179,294)",
        "Gross profit | 103,189",
        "Revenues | 282,483",
    )
    got = _admission(page, filed_at="2025-11-12")
    assert got[("fin:revenue", "2025-09-30", "Q3")] == [
        (-179_294e3, "candidate", "revenue_not_positive"),
        (282_483e3, "admitted", None),
    ]
    assert got[("fin:gross_profit", "2025-09-30", "Q3")] == [(103_189e3, "admitted", None)]


@pytest.mark.parametrize(
    ("equity", "total_equity", "assets", "liabilities", "reason"),
    [
        (1_408_753e3, 504_665e3, None, None, "equity_above_total_equity"),  # DLO
        (1_408_753e3, None, 1_408_753e3, 904_088e3, "equity_equals_total_assets"),  # DLO
        (7_300e3, 7_300e3, 7_400e3, 100e3, None),  # FNV owes almost nothing
        (-9_686e3, -9_680e3, 22_900e3, 32_580e3, None),  # TDG equity is truly negative
        (500e3, 520e3, 1_400e3, 880e3, None),
        (1_408_753e3, None, None, None, None),  # nothing to compare with
    ],
)
def test_equity_is_checked_against_the_stored_balance_sheet(
    equity: float,
    total_equity: float | None,
    assets: float | None,
    liabilities: float | None,
    reason: str | None,
) -> None:
    shown = f"{equity / 1e3:,.0f}" if equity > 0 else f"({-equity / 1e3:,.0f})"
    page = _page("Balance sheet", "As of September 30, 2025", f"Total stockholders' equity|{shown}")
    given = [
        ("fin:total_equity", total_equity),
        ("fin:total_assets", assets),
        ("fin:total_liabilities", liabilities),
    ]
    # a 52/53-week filer's stored balance sheet has its own date for the same quarter end
    known = tuple(
        release.Figure(key, "2025-09-28", "Q3", "USD", value)
        for key, value in given
        if value is not None
    )
    key = ("fin:total_stockholders_equity", "2025-09-30", "Q3")
    got = _admission(page, filed_at="2025-11-12", known=known)
    assert got == {key: [(equity, "candidate" if reason else "admitted", reason)]}
    other = tuple(figure._replace(unit="BRL") for figure in known)
    got = _admission(page, filed_at="2025-11-12", known=other)
    assert got == {key: [(equity, "admitted", None)]}  # another currency is no comparison


def test_equity_is_checked_against_the_release_s_own_balance_sheet() -> None:
    """At print time nothing is stored for the quarter. The totals are read, never stored."""
    page = _page(
        "Balance sheet",
        "As of September 30, 2025 | As of December 31, 2024",
        "Total assets | 1,408,753 | 1,171,159",
        "Total liabilities | 904,088 | 714,153",
        "Total equity | 1,408,753 | 457,006",
    )
    equity = "fin:total_stockholders_equity"
    assert _admission(page, filed_at="2025-11-12") == {
        ("fin:total_assets", "2025-09-30", "Q3"): [(1_408_753e3, "admitted", None)],
        ("fin:total_assets", "2024-12-31", "Q4"): [(1_171_159e3, "admitted", None)],
        (equity, "2025-09-30", "Q3"): [(1_408_753e3, "candidate", "equity_equals_total_assets")],
        (equity, "2024-12-31", "Q4"): [(457_006e3, "admitted", None)],
    }


Q1_TO_Q3 = (12_252e6, 10_599e6, 10_100e6)


@pytest.mark.parametrize(
    ("year", "quarters", "reason"),
    [
        ("10,322", Q1_TO_Q3, "year_equals_one_quarter"),  # QCOM: the year column holds Q4
        ("10,322", Q1_TO_Q3[:2], "year_equals_one_quarter"),
        ("10,322", Q1_TO_Q3[:1], None),  # one other quarter is not enough to tell
        ("20,000", Q1_TO_Q3, "year_below_its_quarters"),
        ("43,273", Q1_TO_Q3, None),
    ],
)
@pytest.mark.parametrize(
    ("metric", "label"),
    [
        ("fin:revenue", "Revenues"),
        ("fin:operating_income", "Operating income"),
        ("fin:net_income", "Net income"),
    ],
)
def test_a_year_that_holds_one_quarter_is_a_candidate(
    metric: str, label: str, year: str, quarters: tuple[float, ...], reason: str | None
) -> None:
    page = _page(
        "Statements of Operations",
        "Three Months Ended September 27, 2026 | Twelve Months Ended September 27, 2026",
        f"{label} | 10,322 | {year}",
        unit="in millions",
    )
    ends = ("2025-12-28", "2026-03-29", "2026-06-28")
    known = tuple(
        release.Figure(metric, end, f"Q{number}", "USD", value)
        for number, (end, value) in enumerate(zip(ends, quarters, strict=False), start=1)
    )
    got = _admission(page, filed_at="2026-11-04", known=known, fye_month=9)
    assert got[(metric, "2026-09-27", "Q4")] == [(10_322e6, "admitted", None)]
    ((_, status, code),) = got[(metric, "2026-09-27", "FY")]
    assert (status, code) == ("candidate" if reason else "admitted", reason)


@pytest.mark.parametrize(
    ("metric", "label", "third", "header", "reason"),
    [
        # a loss in the third quarter can bring the year's income to the fourth quarter's figure
        ("fin:operating_income", "Operating income", -22_851e6, "Q4 and FY", None),
        ("fin:net_income", "Net income", -22_851e6, "Q4 and FY", None),
        # revenue cannot fall below zero: that stored quarter is itself a misreading
        ("fin:revenue", "Revenues", -22_851e6, "Q4 and FY", "year_equals_one_quarter"),
        # without a fourth quarter, three quarters are a floor for revenue only
        ("fin:revenue", "Revenues", 10_100e6, "FY", "year_below_its_quarters"),
        ("fin:net_income", "Net income", 10_100e6, "FY", None),
    ],
)
def test_only_income_can_fall_in_a_later_quarter(
    metric: str, label: str, third: float, header: str, reason: str | None
) -> None:
    year = "Twelve Months Ended September 30, 2026"
    page = (
        _page("Statements of Operations", year, f"{label} | 10,322", unit="in millions")
        if header == "FY"
        else _page(
            "Statements of Operations",
            f"Three Months Ended September 30, 2026 | {year}",
            f"{label} | 10,322 | 10,322",
            unit="in millions",
        )
    )
    known = tuple(
        release.Figure(metric, end, kind, "USD", value)
        for end, kind, value in (
            ("2025-12-31", "Q1", 12_252e6),
            ("2026-03-31", "Q2", 10_599e6),
            ("2026-06-30", "Q3", third),
        )
    )
    got = _admission(page, filed_at="2026-11-04", known=known, fye_month=9)
    status = "candidate" if reason else "admitted"
    assert got[(metric, "2026-09-30", "FY")] == [(10_322e6, status, reason)]


def test_an_impossible_stored_quarter_does_not_hide_the_page_s_own() -> None:
    page = _page(
        "Statements of Operations",
        "Three Months Ended September 30, 2026 | Twelve Months Ended September 30, 2026",
        "Revenues | 10,322 | 10,322",
        unit="in millions",
    )
    known = tuple(
        release.Figure("fin:revenue", end, kind, "USD", value)
        for end, kind, value in (
            ("2025-12-31", "Q1", 12_252e6),
            ("2026-03-31", "Q2", 10_599e6),
            ("2026-06-30", "Q3", 10_100e6),
            ("2026-09-30", "Q4", -22_629e6),  # a misread year less its nine months
        )
    )
    got = _admission(page, filed_at="2026-11-04", known=known, fye_month=9)
    assert got[("fin:revenue", "2026-09-30", "FY")] == [
        (10_322e6, "candidate", "year_equals_one_quarter")
    ]


@pytest.mark.parametrize(
    ("metric", "label"),
    [("fin:revenue", "Revenues"), ("fin:operating_income", "Operating income")],
)
def test_a_fourth_quarter_derived_from_a_misread_year_does_not_vouch_for_it(
    tmp_path: Path, metric: str, label: str
) -> None:
    page = _page(
        "Statements of Operations",
        "Three Months Ended September 30, 2026 | Twelve Months Ended September 30, 2026",
        f"{label} | 10,322 | 10,322",
        unit="in millions",
    )
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    issuer = store.ensure_issuer("ACME")
    store.set_fiscal_year_end(issuer, "0930")
    store.ensure_metrics([{"key": metric, "family": "financial", "label": label}])
    base = {
        "issuer_id": issuer, "metric_key": metric, "dims_json": "{}", "unit": "USD",
        "kind": "reported", "status": "admitted", "extractor": release.EXTRACTOR,
    }  # fmt: skip
    derived = {
        "kind": "derived", "formula_id": release.DERIVE_FORMULA,
        "extractor": release.DERIVE_FORMULA,
    }  # fmt: skip
    for end, kind, value, more in (
        ("2025-12-31", "Q1", 12_252e6, {}),
        ("2026-03-31", "Q2", 10_599e6, {}),
        ("2026-06-30", "Q3", 10_100e6, {}),
        ("2026-09-30", "Q4", -22_629e6, derived),
    ):
        store.insert_one(
            "facts", {**base, **more, "period_end": end, "period_type": kind, "value": value}
        )
    store.commit()
    got = acquire.store_bytes(
        store, ticker="ACME", source="sec_edgar", kind="sec_earnings_filing",
        url="https://example.com/a.htm", content=page.encode(),
        period_end="2026-09-30", filed_at="2026-11-04",
    )  # fmt: skip
    assert got.document_id is not None
    extract.document(store, got.document_id)
    years = [
        (r["status"], r["reason_code"])
        for r in store.release_facts(issuer, (release.EXTRACTOR,))
        if r["period_type"] == "FY"
    ]
    assert years == [("candidate", "year_equals_one_quarter")]
    store.close()


def test_a_release_is_checked_against_the_stored_quarters(tmp_path: Path) -> None:
    """``extract.document`` passes the filing date and the stored figures. A refused year gives
    no derived quarter, and a fact the owner rejected is no reference."""
    page = _page(
        "Statements of Operations",
        "Twelve Months Ended September 30, 2026 | Three Months Ending December 31, 2026",
        "Revenues | 10,322 | 11,000",
        unit="in millions",
    )
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    issuer = store.ensure_issuer("ACME")
    store.set_fiscal_year_end(issuer, "0930")
    store.ensure_metrics([{"key": "fin:revenue", "family": "financial", "label": "revenue"}])
    base = {
        "issuer_id": issuer, "metric_key": "fin:revenue", "dims_json": "{}", "unit": "USD",
        "kind": "reported", "status": "admitted", "extractor": extract.COMPANYFACTS_EXTRACTOR,
    }  # fmt: skip
    ids = [
        store.insert_one("facts", {**base, "period_end": end, "period_type": kind, "value": value})
        for end, kind, value in (
            ("2025-12-31", "Q1", 12_252e6),
            ("2026-03-31", "Q2", 10_599e6),
            ("2026-06-30", "Q3", 10_100e6),
            ("2026-09-30", "Q4", 10_322e6),
        )
    ]
    store.insert_one(
        "facts",
        {**base, "period_end": "2026-06-30", "period_type": "9M", "value": 32_951e6,
         "extractor": release.EXTRACTOR},
    )  # fmt: skip
    store.commit()

    def read(name: str) -> list[tuple[str, str, str | None]]:
        got = acquire.store_bytes(
            store, ticker="ACME", source="sec_edgar", kind="sec_earnings_filing",
            url=f"https://example.com/{name}", content=f"{page}<!-- {name} -->".encode(),
            period_end="2026-09-30", filed_at="2026-11-04T21:05:00+00:00",
        )  # fmt: skip
        assert got.document_id is not None
        extract.document(store, got.document_id)
        rows = store.release_facts(issuer, (release.EXTRACTOR, release.DERIVE_FORMULA))
        return [
            (r["period_type"], r["status"], r["reason_code"])
            for r in rows
            if r["document_id"] == got.document_id
        ]

    assert read("a.htm") == [
        ("FY", "candidate", "year_equals_one_quarter"),
        (None, "admitted", None),  # the quarter ahead is a claim
    ]
    for fact_id in ids[:2]:
        facts.override(store, fact_id, "reject", "misread")
    assert read("b.htm")[0] == ("FY", "admitted", None)
    store.close()


def test_a_derived_quarter_that_cannot_be_is_kept_once_as_a_candidate(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    issuer = store.ensure_issuer("ACME")
    store.ensure_metrics([{"key": "fin:revenue", "family": "financial", "label": "revenue"}])
    base = {
        "issuer_id": issuer, "metric_key": "fin:revenue", "kind": "reported", "unit": "USD",
        "extractor": release.EXTRACTOR, "status": "admitted", "raw_value_text": "x",
        "captured_at": "2026-10-30",
    }  # fmt: skip
    store.insert_rows(
        "facts",
        [
            {**base, "period_end": "2025-06-30", "period_type": "6M", "value": -50.0},
            {**base, "period_end": "2025-09-30", "period_type": "9M", "value": 40.0},
            {**base, "period_end": "2026-06-30", "period_type": "6M", "value": 50.0},
            {**base, "period_end": "2026-09-30", "period_type": "9M", "value": 40.0},
        ],
    )
    assert release.derive_quarters(store, issuer, 12) == 2
    assert release.derive_quarters(store, issuer, 12) == 0
    rows = store.release_facts(issuer, (release.DERIVE_FORMULA,))
    assert [(r["period_end"], r["value"], r["status"], r["reason_code"]) for r in rows] == [
        ("2025-09-30", 90.0, "candidate", "opposite_sign_spans"),
        ("2026-09-30", -10.0, "candidate", "revenue_not_positive"),
    ]
    store.close()


def _income_page(title: str, header: str, value: str) -> str:
    return _page(title, header, f"Net income (loss) | {value}", unit="in millions")


@pytest.mark.parametrize(
    ("title", "header"),
    [
        ("Consolidated interim statements of changes in equity", ""),  # ONON
        ("CONDENSED CONSOLIDATED STATEMENTS OF SHAREHOLDERS&#8217; EQUITY", ""),
        ("Statements of Changes in Noncontrolling Interests and Stockholders' Equity", ""),
        ("Consolidated Statements of Stockholders' (Deficit) Equity", ""),
        ("Consolidated Statements of Shareowners' Equity", ""),
        ("Consolidated changes in shareholders' equity", ""),
        ("Interim financial statements", "Retained earnings"),
        ("Interim financial statements", "Total shareholders' equity"),
        ("Interim financial statements", "Statement of changes in equity"),
    ],
)
def test_net_income_is_not_read_from_a_statement_of_changes_in_equity(
    title: str, header: str
) -> None:
    span = "Three Months Ended June 30, 2025"
    equity = _income_page(title, f"{header} {span}", "105.0")
    income = _income_page("Condensed consolidated income statement", span, "(40.9)")
    got = _admission(equity + income, filed_at="2025-08-12")
    assert got == {("fin:net_income", "2025-06-30", "Q2"): [(-40.9e6, "admitted", None)]}


@pytest.mark.parametrize(
    "title",
    [
        "Consolidated statements of operations",
        # the last statement named is the table's own title
        "Statements of changes in equity. Statements of cash flows. Statements of operations",
        "See the statement of changes in equity. Condensed consolidated income statement",
        "Return on equity rose. Reconciliation of net income",
        "Total equity 900 850 Statements of profit or loss",
    ],
)
def test_net_income_is_read_from_other_tables(title: str) -> None:
    page = _income_page(title, "Three Months Ended June 30, 2025", "105.0")
    got = _admission(page, filed_at="2025-08-12")
    assert got == {("fin:net_income", "2025-06-30", "Q2"): [(105e6, "admitted", None)]}


_QUARTERS = "Three Months Ended September 28, 2025 | Three Months Ended September 29, 2024"
_REVENUE = "Total revenues | 11,270 | 10,244"
_REVENUE_ONLY = {
    ("fin:revenue", "2025-09-28", "Q4"): [(11_270e6, "admitted", None)],
    ("fin:revenue", "2024-09-29", "Q4"): [(10_244e6, "admitted", None)],
}


@pytest.mark.parametrize("heading", ["Net loss per share", "Diluted (loss) earnings per share:"])
@pytest.mark.parametrize(
    "row",
    [
        "Net income | (2.89) | 2.59",  # QCOM
        "Net income (loss) | (3) | 2",  # no decimal point tells it from money
        "Profit attributable to owners of the parent | (2.89) | 2.59",  # IFRS
        "Operating income | (2.89) | 2.59",
    ],
)
def test_a_row_below_a_per_share_heading_is_no_money_total(heading: str, row: str) -> None:
    """QCOM: a loss per share of 2.89 was a net income of -2,890,000."""
    page = _page("Statements of Operations", _QUARTERS, _REVENUE, heading, row, unit="in millions")
    assert _admission(page, filed_at="2025-11-05", fye_month=9) == _REVENUE_ONLY


def test_money_rows_after_the_rows_of_a_per_share_heading_are_admitted() -> None:
    page = _page(
        "Results",
        _QUARTERS,
        "Earnings per share:",
        "Basic | 1.40 | 1.30",
        "Diluted | 1.38 | 1.28",
        "Net income | 1,512 | 998",  # the comma makes 998 money too
        "Net cash provided by operating activities | 3,012 | 2,498",
        unit="in millions",
    )
    assert _admission(page, filed_at="2025-11-05", fye_month=9) == {
        ("fin:eps_diluted", "2025-09-28", "Q4"): [(1.38, "admitted", None)],
        ("fin:eps_diluted", "2024-09-29", "Q4"): [(1.28, "admitted", None)],
        ("fin:net_income", "2025-09-28", "Q4"): [(1_512e6, "admitted", None)],
        ("fin:net_income", "2024-09-29", "Q4"): [(998e6, "admitted", None)],
        ("fin:net_cash_from_operating", "2025-09-28", "Q4"): [(3_012e6, "admitted", None)],
        ("fin:net_cash_from_operating", "2024-09-29", "Q4"): [(2_498e6, "admitted", None)],
    }


def test_a_per_share_row_in_flattened_text_is_no_money_total() -> None:
    page = (
        "<p>(In millions, except per share data) Three Months Ended September 28, 2025 2024 "
        "Total revenues 11,270 10,244 Net loss per share: Profit for the period (2.89) 2.59</p>"
    )
    got = _admission(page, filed_at="2025-11-05", fye_month=9)
    assert {key[0] for key in got} == {"fin:revenue"}


def test_net_income_per_share_named_in_the_label_is_no_money_total() -> None:
    row = "Net income attributable to Acme per diluted share | (2.89) | 2.59"
    page = _page("Statements of Operations", _QUARTERS, _REVENUE, row, unit="in millions")
    assert _admission(page, filed_at="2025-11-05", fye_month=9) == _REVENUE_ONLY


@pytest.mark.parametrize(
    "heading",
    [
        "TOTAL (MILLIONS, EXCEPT PER SHARE AMOUNTS)",  # BN
        "U.S. dollars in millions and per share data in dollars",
        "Shares used in computing net income per share",
        "Reconciliation of net income to diluted earnings per share",
    ],
)
def test_net_income_below_a_heading_that_only_mentions_per_share_is_money(heading: str) -> None:
    row = "Net income | 512 | 498"  # no comma, so the heading alone decides
    page = _page("Results", _QUARTERS, _REVENUE, heading, row, unit="in millions")
    got = _admission(page, filed_at="2025-11-05", fye_month=9)
    assert got[("fin:net_income", "2025-09-28", "Q4")] == [(512e6, "admitted", None)]


def test_attributable_net_income_beats_consolidated_total_and_skips_noncontrolling() -> None:
    """BN: consolidated net income ($1,518M) sits above attributable ($160M) and NCI ($1,358M)."""
    page = _page(
        "Statements of Operations",
        "Three Months Ended September 30, 2025 | Three Months Ended September 30, 2024",
        "Total revenues | 2,000 | 1,900",
        "Net income | 1,518 | 1,400",
        "Net income attributable to noncontrolling interests | 1,358 | 1,250",
        "Net income attributable to Brookfield shareholders | 160 | 150",
        unit="in millions",
    )
    got = _admission(page, filed_at="2025-11-10", fye_month=12)
    q3 = got[("fin:net_income", "2025-09-30", "Q3")]
    assert q3[0] == (160e6, "admitted", None)
    assert all(val != 1_358e6 for val, _, _ in q3)
    assert (1_518e6, "candidate", "conflicting_row_in_document") in q3


def test_standard_net_income_still_admits_without_attributable_line() -> None:
    page = _page(
        "Statements of Operations",
        "Three Months Ended September 30, 2025 | Three Months Ended September 30, 2024",
        "Net income | 500 | 450",
        unit="in millions",
    )
    got = _admission(page, filed_at="2025-11-10", fye_month=12)
    assert got[("fin:net_income", "2025-09-30", "Q3")] == [(500e6, "admitted", None)]


def test_total_revenue_beats_net_revenue_when_both_appear() -> None:
    """COIN: Net revenue ($1,762.9M) sits above Total revenue ($1,868.7M)."""
    page = _page(
        "Statements of Operations",
        "Three Months Ended September 30, 2025 | Three Months Ended September 30, 2024",
        "Net revenue | 1,762.9 | 1,130.0",
        "Other revenue | 105.8 | 75.0",
        "Total revenue | 1,868.7 | 1,205.0",
        unit="in millions",
    )
    got = _admission(page, filed_at="2025-11-05", fye_month=12)
    q3 = got[("fin:revenue", "2025-09-30", "Q3")]
    assert q3[0] == (1_868.7e6, "admitted", None)
    assert (1_762.9e6, "candidate", "conflicting_row_in_document") in q3


def test_net_revenues_still_admits_when_sole_top_line() -> None:
    page = _page(
        "Statements of Operations",
        "Three Months Ended September 30, 2025 | Three Months Ended September 30, 2024",
        "Net revenues | 900 | 820",
        unit="in millions",
    )
    got = _admission(page, filed_at="2025-11-05", fye_month=12)
    assert got[("fin:revenue", "2025-09-30", "Q3")] == [(900e6, "admitted", None)]


def test_cross_source_q4_derivation_and_same_end_q1_and_non_flow_guards(tmp_path: Path) -> None:
    """M-54: FY (companyfacts 20-F) minus Q1+Q2+Q3 (6-K releases) derives Q4 for flow metrics,
    skips per-share/instant items and basis mismatches, and extract._quarters_from_ytd derives
    Q1 = 6M - Q2 when 6M and Q2 share the same period_end."""
    store = KernelStore.create(tmp_path / "m54.db")
    store.begin()
    iid = store.ensure_issuer("FNV")
    store.ensure_metrics(
        [
            {"key": "fin:revenue", "family": "financial", "label": "revenue"},
            {"key": "fin:eps_diluted", "family": "financial", "label": "eps_diluted"},
            {"key": "fin:cash_and_equivalents", "family": "financial", "label": "cash"},
        ]
    )
    # 6-K release Q1-Q3 revenue + 20-F companyfacts FY revenue -> derives Q4 = 400
    for end, pt, val, ext in (
        ("2025-03-31", "Q1", 300e6, release.EXTRACTOR),
        ("2025-06-30", "Q2", 310e6, release.EXTRACTOR),
        ("2025-09-30", "Q3", 320e6, release.EXTRACTOR),
        ("2025-12-31", "FY", 1_330e6, extract.COMPANYFACTS_EXTRACTOR),
    ):
        store.insert_one(
            "facts",
            {
                "issuer_id": iid,
                "metric_key": "fin:revenue",
                "period_end": end,
                "period_type": pt,
                "dims_json": "{}",
                "value": val,
                "unit": "USD",
                "currency": "USD",
                "basis": "IFRS",
                "kind": "reported",
                "extractor": ext,
                "status": "admitted",
                "captured_at": "2026-03-01",
            },
        )
    # Non-flow EPS must NEVER be subtracted to derive Q4
    for end, pt, val in (
        ("2025-03-31", "Q1", 1.0),
        ("2025-06-30", "Q2", 1.1),
        ("2025-09-30", "Q3", 1.2),
        ("2025-12-31", "FY", 4.5),
    ):
        store.insert_one(
            "facts",
            {
                "issuer_id": iid,
                "metric_key": "fin:eps_diluted",
                "period_end": end,
                "period_type": pt,
                "dims_json": "{}",
                "value": val,
                "unit": "USD/shares",
                "currency": "USD",
                "basis": "IFRS",
                "kind": "reported",
                "extractor": release.EXTRACTOR,
                "status": "admitted",
                "captured_at": "2026-03-01",
            },
        )
    store.commit()
    assert release.derive_quarters(store, iid, 12) == 1
    q4 = store.conn.execute(
        "SELECT metric_key, period_end, period_type, value, status FROM facts "
        "WHERE issuer_id = ? AND kind = 'derived'",
        (iid,),
    ).fetchall()
    assert len(q4) == 1
    assert (q4[0]["metric_key"], q4[0]["period_end"], q4[0]["period_type"]) == (
        "fin:revenue",
        "2025-12-31",
        "Q4",
    )
    assert q4[0]["value"] == pytest.approx(400e6)
    assert q4[0]["status"] == "admitted"
    store.close()

    # Same-end 6M - Q2 -> Q1 via public extract.companyfacts_rows
    payload = {
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {
                                "start": "2025-01-01",
                                "end": "2025-06-30",
                                "val": 250.0,
                                "form": "10-Q",
                                "filed": "2025-08-01",
                                "accn": "0001-25-000001",
                            },
                            {
                                "start": "2025-04-01",
                                "end": "2025-06-30",
                                "val": 130.0,
                                "form": "10-Q",
                                "filed": "2025-08-01",
                                "accn": "0001-25-000001",
                            },
                        ]
                    }
                }
            }
        }
    }
    cf_rows = extract.companyfacts_rows(
        payload, issuer_id=1, document_id=1, captured_at="2025-08-02", stated_fye_month=12
    )
    q1 = next(
        r
        for r in cf_rows
        if r["metric_key"] == "fin:revenue"
        and r["period_end"] == "2025-03-31"
        and r["period_type"] == "Q1"
    )
    assert q1["kind"] == "derived" and q1["period_start"] == "2025-01-01"
    assert q1["value"] == pytest.approx(120.0) and q1["status"] == "admitted"


def test_generic_release_lines_extract_eps_shares_cash_assets_sbc_safely() -> None:
    """M-55: diluted EPS stays 1.0 scale and skips basic; diluted shares scale with table;
    cash reads balance sheet only; assets and SBC extract cleanly."""
    income = _page(
        "Statements of Operations",
        "Three Months Ended September 30, 2025 | Three Months Ended September 30, 2024",
        "Total revenues | 2,000 | 1,800",
        "Stock-based compensation | 120 | 100",
        "Basic earnings per share | 2.10 | 1.90",
        "Net income per share | 2.10 | 1.90",
        "Diluted earnings per share | 2.05 | 1.85",
        "Weighted average common shares | 100 | 98",
        "Weighted average shares — diluted | 105 | 102",
        unit="in millions",
    )
    balance = _page(
        "Consolidated Balance Sheets",
        "As of September 30, 2025 | As of December 31, 2024",
        "Cash and cash equivalents | 4,500 | 4,100",
        "Total assets | 15,000 | 14,200",
        unit="in millions",
    )
    got_inc = _admission(income, filed_at="2025-11-05", fye_month=12)
    assert got_inc[("fin:eps_diluted", "2025-09-30", "Q3")] == [(2.05, "admitted", None)]
    assert got_inc[("fin:weighted_avg_shares_diluted", "2025-09-30", "Q3")] == [
        (105e6, "admitted", None)
    ]
    assert got_inc[("fin:stock_based_compensation", "2025-09-30", "Q3")] == [
        (120e6, "admitted", None)
    ]
    got_bs = _admission(balance, filed_at="2025-11-05", fye_month=12)
    assert got_bs[("fin:cash_and_equivalents", "2025-09-30", "Q3")] == [(4_500e6, "admitted", None)]
    assert got_bs[("fin:total_assets", "2025-09-30", "Q3")] == [(15_000e6, "admitted", None)]


def test_an_exact_figure_takes_the_place_of_its_rounded_one() -> None:
    def table(unit: str, value: str) -> str:
        row = f"<tr><td>Total revenue</td><td>{value}</td></tr>"
        head = "<tr><td></td><td>Three Months Ended September 30, 2026</td></tr>"
        return f"<p>Results ({unit})</p><table>{head}{row}</table>"

    key = ("fin:revenue", "2026-09-30", "Q3")
    rounded, exact = table("in millions", "$895"), table("in thousands", "894,957")
    for page in (rounded + exact, exact + rounded):
        assert _admission(page)[key] == [(894_957_000.0, "admitted", None)]
    clash = _admission(rounded + table("in thousands", "871,002"))[key]
    assert [status for _, status, _ in clash] == ["admitted", "candidate"]


def test_repair_adds_what_the_reader_gained_and_recuts_the_kept_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    page = _page("Results", "Three Months Ended September 30, 2026", "Total revenue | 894,957")
    got = acquire.store_bytes(
        store, ticker="ACME", source="issuer", kind="sec_earnings_filing",
        url="https://example.com/ex99.htm", content=page.encode(), period_end="2026-09-30",
    )  # fmt: skip
    assert got.document_id is not None

    parse = tables.parse

    def unseen(html: str, *, fye_month: int = 12) -> list[tables.Table]:
        found = parse(html, fye_month=fye_month)
        for table in found:
            table.scale = None
            for cell in table.cells:
                cell.scale = 1.0
        return found

    with monkeypatch.context() as blind:  # a reader that missed the scale
        blind.setattr(tables, "parse", unseen)
        assert extract.document(store, got.document_id).facts == 0
    store.commit()

    def kept() -> tuple[int, str, set[float]]:
        (row,) = [p for p in store.passages(document_id=got.document_id) if p["kind"] == "table"]
        return row["id"], row["text"], {c["scale"] for c in json.loads(row["cells_json"])}

    before = kept()
    assert before[2] == {1.0}
    preview = extract.repair_facts(store, "ACME")
    assert (preview["counts"], preview["tables"], kept()) == ({"add": 1}, 1, before)
    extract.repair_facts(store, "ACME", apply=True)
    assert kept() == (before[0], before[1], {1e3})
    again = extract.repair_facts(store, "ACME")
    assert (again["counts"], again["tables"]) == ({}, 0)


REPAIR_END = "2026-09-30"


def _keep_release(store: KernelStore, name: str, page: str) -> int:
    got = acquire.store_bytes(
        store, ticker="ACME", source="issuer", kind="sec_earnings_filing",
        url=f"https://example.com/{name}.htm", content=page.encode(), period_end=REPAIR_END,
        filed_at="2026-10-30T00:00:00+00:00",
    )  # fmt: skip
    assert got.document_id is not None
    return got.document_id


def _repair_revenue(store: KernelStore, doc: int, value: float, **fields: Any) -> int:
    issuer_id = store.issuer_id("ACME")
    metric = fields.get("metric_key", "fin:revenue")
    store.ensure_metrics([{"key": metric, "family": "financial", "label": metric[4:]}])
    row = {
        "issuer_id": issuer_id, "document_id": doc, "metric_key": "fin:revenue",
        "period_end": REPAIR_END, "period_type": "Q3", "dims_json": "{}",
        "value": value, "unit": "USD", "currency": "USD", "kind": "reported",
        "status": "admitted", "extractor": release.EXTRACTOR,
    }  # fmt: skip
    return store.insert_one("facts", row | fields)


def test_a_row_that_differs_from_the_filing_gives_its_place_to_the_one_that_agrees() -> None:
    """A department's stock pay comes first in the release; last year's total is on file."""
    metric = "fin:stock_based_compensation"
    head = "| Three Months Ended September 30, 2026 | Three Months Ended September 30, 2025"
    page = "".join(
        _page(title, head.removeprefix("|"), f"Stock-based compensation | {now} | {then}")
        for title, now, then in (
            ("Research and development", "40,000", "35,000"),
            ("Cash flows", "100,000", "90,000"),
        )
    )
    found = tables.parse(page, fye_month=12)
    filed = [release.Figure(metric, "2025-09-30", "Q3", "USD", 90e6)]
    rows = release.facts_from_tables(
        found, [1, 2], ticker="ACME", issuer_id=1, document_id=1, captured_at="x", fye_month=12,
        filed_at="2026-10-30", filed=filed,
    )  # fmt: skip
    assert {(r["period_end"], r["value"], r["reason_code"]) for r in rows} == {
        ("2026-09-30", 100e6, None),
        ("2025-09-30", 90e6, None),
        ("2026-09-30", 40e6, "conflicting_row_in_document"),
        ("2025-09-30", 35e6, "differs_from_filing"),
    }


def test_stock_pay_is_never_negative() -> None:
    reason = release.implausible("fin:stock_based_compensation", -5.0, "2026-09-30", "Q3", "USD")
    assert reason == "never_negative"


def test_repair_holds_an_addition_another_release_contradicts(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    header = "Three Months Ended September 30, 2026"
    first = _keep_release(store, "first", _page("Results", header, "Total revenue | 245,800"))
    _keep_release(store, "second", _page("Results", header, "Total revenue | 122,000"))
    _repair_revenue(store, first, 245.8e6)
    store.commit()
    got = extract.repair_facts(store, "ACME", apply=True)
    assert got["counts"] == {}
    assert [(h["action"], h["reason"]) for h in got["held"]] == [
        ("add", "another source states a different figure")
    ]


def test_a_currency_impact_row_is_not_the_tables_currency() -> None:
    header = "Three Months Ended September 30, 2026"
    page = _page("Results", header, "Total revenue | 90,000", "USD impact | 1,000")
    (table,) = tables.parse(page, fye_month=12)
    assert table.currency is None


def test_repair_does_not_move_a_figure_out_of_the_issuers_currency(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    header = "Three Months Ended September 30, 2026"
    page = _page("Results", header, "Total revenue | 90", unit="CHF in millions")
    doc = _keep_release(store, "release", page)
    _repair_revenue(store, doc, 90e6)  # in USD, the issuer's own
    store.commit()
    got = extract.repair_facts(store, "ACME", apply=True)
    assert [h["action"] for h in got["held"]] == ["withdraw"]


def test_repair_keeps_the_table_an_added_figure_comes_from(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    page = _page("Results", "Three Months Ended September 30, 2026", "Total revenue | 90,000")
    doc = _keep_release(store, "release", page)
    assert extract.repair_facts(store, "ACME", apply=True)["counts"] == {"add": 1}
    (fact,) = store.release_facts(1, (release.EXTRACTOR,))
    (passage,) = store.passages(ids=[fact["passage_id"]])
    assert passage["document_id"] == doc and "90,000" in passage["text"]
    assert extract.repair_facts(store, "ACME", apply=True)["counts"] == {}
    assert len(store.passages(document_id=doc)) == 1


def test_repair_holds_two_new_figures_that_contradict_each_other(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    for name, value in (("one", "100,000"), ("two", "130,000")):
        header = "Three Months Ended September 30, 2026"
        _keep_release(store, name, _page("Results", header, f"Total revenue | {value}"))
    got = extract.repair_facts(store, "ACME", apply=True)
    assert got["counts"] == {} and [h["action"] for h in got["held"]] == ["add", "add"]


def test_repair_does_not_bring_back_a_figure_the_owner_rejected(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    header = "Three Months Ended September 30, 2026"
    doc = _keep_release(store, "release", _page("Results", header, "Total revenue | 90,000"))
    fact = _repair_revenue(store, doc, 90e6, status="candidate")
    store.commit()
    facts.override(store, fact, "reject", "not the company's revenue")
    got = extract.repair_facts(store, "ACME", apply=True)
    assert got["counts"] == {} and got["held"] == []


def test_repair_works_out_a_saved_calculation_again(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    header = "Three Months Ended September 30, 2026"
    page = _page("Results", header, "Total revenue | 90", "Net income | 30", unit="USD in millions")
    doc = _keep_release(store, "release", page)
    _repair_revenue(store, doc, 90e9)  # a thousand times too large
    _repair_revenue(store, doc, 30e6, metric_key="fin:net_income")
    store.commit()
    before = calc.derive(store, "ACME", "net_margin@1", REPAIR_END, "Q3")
    assert not isinstance(before, calc.Failure)
    assert extract.repair_facts(store, "ACME", apply=True)["counts"] == {"replace": 1}
    (fact,) = facts.get(store, "ACME", ["calc:net_margin"]).facts
    assert fact.fact_id != before[0] and fact.value == pytest.approx(100 * 30 / 90)


def test_a_new_table_does_not_hide_the_one_it_moved_down(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    header = "Three Months Ended September 30, 2026"
    first = _page("Results", header, "Total revenue | 90,000")
    doc = _keep_release(store, "release", _page("Income", header, "Net income | 30,000") + first)
    _, table = tables.parse(first + first, fye_month=12)
    moved = store.insert_one("passages", {
        "document_id": doc, "kind": "table", "text": table.text(), "cells_json": "[]",
        "locator_json": json.dumps({"table": 0, "source": "html", "current": True}),
    })  # fmt: skip
    _repair_revenue(store, doc, 90e6, passage_id=moved)
    store.commit()
    assert extract.repair_facts(store, "ACME", apply=True)["counts"] == {"add": 1}
    assert len(store.passages(document_id=doc)) == 2
    assert moved not in extract.replaced_tables(store, doc)


def test_repair_names_a_missing_file(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    header = "Three Months Ended September 30, 2026"
    doc = _keep_release(store, "release", _page("Results", header, "Total revenue | 90,000"))
    _repair_revenue(store, doc, 90e6)
    store.commit()
    (sha,) = store.conn.execute("SELECT sha256 FROM documents WHERE id = ?", (doc,)).fetchone()
    store.blob(str(sha)).unlink()
    assert extract.repair_facts(store, "ACME", releases_only=True)["unread"] == [doc]


@pytest.mark.parametrize(
    ("printed", "filed", "kept"), [("33", 32e6, True), ("25", 32e6, False), ("25", 0.0, True)]
)
def test_a_quarter_computed_from_filings_allows_only_their_rounding(
    tmp_path: Path, printed: str, filed: float, kept: bool
) -> None:
    """A year less nine months, each in millions, can be 1 off the quarter a release states."""
    store = KernelStore.create(tmp_path / "k.db")
    header = "Three Months Ended September 30, 2026"
    page = _page("Results", header, f"Net income | {printed}", unit="USD in millions")
    doc = _keep_release(store, "release", page)
    metric = "fin:net_income"
    _repair_revenue(store, doc, float(printed) * 1e6, metric_key=metric)
    _repair_revenue(
        store,
        doc,
        filed,
        metric_key=metric,
        kind="derived",
        extractor=extract.COMPANYFACTS_EXTRACTOR,
    )
    store.commit()
    got = extract.repair_facts(store, "ACME", releases_only=True)
    assert got["counts"] == ({} if kept else {"demote": 1}) and got["held"] == []


def test_repair_adds_only_what_is_missing_and_leaves_what_stands(tmp_path: Path) -> None:
    """Another copy, another rounding or a second source of a figure on file changes nothing."""
    store = KernelStore.create(tmp_path / "k.db")
    header = "Three Months Ended September 30, 2026"
    rows = ("Total revenue | 245,834", "Net income | 30,000")
    doc = _keep_release(store, "one", _page("Results", header, *rows))
    _keep_release(store, "two", _page("Results", header, *rows))
    kept = [_repair_revenue(store, doc, 245.8e6), _repair_revenue(store, doc, 245.8e6)]
    store.commit()
    got = extract.repair_facts(store, "ACME", apply=True)
    assert got["counts"] == {"add": 1} and got["held"] == []
    assert got["changes"][0]["metric_key"] == "fin:net_income"
    assert {row["status"] for row in store.facts_by_id(kept)} == {"admitted"}
    assert extract.repair_facts(store, "ACME")["counts"] == {}


def test_a_result_misread_as_a_year_ahead_is_not_guidance(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    head = "FY2026 Third Quarter | FY2026 Nine Months"
    page = _page("Results", head, "Total revenue | 2,530 | 7,580", unit="USD in millions")
    _keep_release(store, "release", page)
    extract.repair_facts(store, "ACME", apply=True)
    assert commitments.claims(store, "ACME") == []


def test_a_table_that_looks_ahead_is_stored_as_guidance(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    ahead = "Range for Three Months Ending December 31, 2026"
    page = _page(
        "Targets", f"{ahead} | {ahead}", "Total revenue | 2,530 | 2,580", unit="USD in millions"
    )
    doc = _keep_release(store, "release", page)
    _repair_revenue(store, doc, 2530e6, period_end="2026-12-31", period_type="Q4")  # as a result
    store.commit()
    assert extract.repair_facts(store, "ACME", apply=True)["counts"] == {"guidance": 1}
    assert not facts.get(store, "ACME", ["fin:revenue"]).facts
    (claim,) = commitments.claims(store, "ACME")
    assert (claim.metric_key, claim.target, claim.made, claim.span, claim.comparator) == (
        "fin:revenue", "2026-12-31", "2026-09-30", "quarter", "range",
    )  # fmt: skip
    assert (claim.low, claim.high, claim.unit) == (2530e6, 2580e6, "USD")
    assert claim.passage_id is not None and "2,530 to 2,580" in claim.quote
    assert extract.repair_facts(store, "ACME")["counts"] == {}


@pytest.mark.parametrize(
    ("old", "new", "sec", "action", "reason"),
    [
        (100_000, 100_900, 100_200, "demote", "supports the old"),
        (100_000, 110_000, None, "replace", "more than 1%"),
        (100_000, 110_000, 110_300, "replace", None),
        (100_000, 100, None, "replace", None),
        (100_000, -100_000, None, "replace", None),
        (100_000, -100_000, 100_200, "demote", "supports the old"),
        (100_000, None, None, "withdraw", "no admitted figure preserves"),
        (100_000, None, 100_200, "withdraw", "supports the old"),
        (100_000, None, 110_000, "withdraw", None),
        (None, 100_000, None, "add", None),
    ],
)
def test_release_repair_safety_rules(
    tmp_path: Path, old: int | None, new: int | None, sec: int | None,
    action: str, reason: str | None,
) -> None:  # fmt: skip
    store = KernelStore.create(tmp_path / "k.db")
    metric = "fin:net_income"
    row = f"Net income | {new}" if new is not None else "None | 0"
    doc = _keep_release(store, "release", _page("Results", "Three Months Ended Sep 30, 2026", row))
    old_id = _repair_revenue(store, doc, old * 1000, metric_key=metric) if old is not None else None
    if sec is not None:
        sec_doc = acquire.store_bytes(
            store, ticker="ACME", source="sec_edgar", kind="sec_companyfacts_snapshot",
            url="https://example.com/facts.json", content=b'{"facts":{}}', period_end=REPAIR_END,
        )  # fmt: skip
        assert sec_doc.document_id is not None
        _repair_revenue(
            store, sec_doc.document_id, sec * 1000, extractor=extract.COMPANYFACTS_EXTRACTOR,
            period_end="2026-09-28", metric_key=metric,
        )  # fmt: skip
        for slot in (
            {"currency": "CHF", "unit": "CHF"},
            {"period_type": "9M"},
            {"period_end": "2026-09-15"},
        ):
            _repair_revenue(
                store, sec_doc.document_id, 999_000_000, extractor=extract.COMPANYFACTS_EXTRACTOR,
                metric_key=metric, **slot,
            )  # fmt: skip
    store.commit()
    issuer_id = store.issuer_id("ACME")
    assert issuer_id is not None

    def values() -> list[float]:
        return [
            r["value"] for r in store.admitted_facts(issuer_id, [metric])
            if r["document_id"] == doc
        ]  # fmt: skip

    preview = extract.repair_facts(store, "ACME")
    old_values = [old * 1000] if old is not None else []
    assert values() == old_values
    applied = extract.repair_facts(store, "ACME", apply=True)
    assert applied == preview | {"applied": True}
    if reason:
        (held,) = applied["held"]
        assert (held["action"], held["old_fact_id"], held["document_id"]) == (action, old_id, doc)
        assert reason in held["reason"]
        assert applied["counts"] == {} and values() == old_values
    else:
        assert applied["counts"] == {action: 1} and applied["held"] == []
        assert values() == ([new * 1000] if new is not None else [])


def test_facts_repair_cli_applies_only_safe_changes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def swiss_francs(_: str) -> str:
        return "CHF"

    monkeypatch.setattr(issuers, "currency", swiss_francs)
    db = tmp_path / "k.db"
    store = KernelStore.create(db)
    header = "Three Months Ended September 30, 2026"
    page = _page("Results", header, "Total revenue | 220,000", unit="USD in thousands")
    doc = _keep_release(store, "different", page)
    _repair_revenue(store, doc, 200e6)
    swiss = _keep_release(
        store, "swiss", _page("Results", header, "Total revenue | 90", unit="CHF in millions")
    )
    _repair_revenue(store, swiss, 90e6)
    store.commit()
    args = ["facts", "repair", "--db", str(db), "--ticker", "ACME"]
    assert cli.main(args) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["applied"] is False and preview["counts"] == {"add": 1, "withdraw": 1}
    assert cli.main([*args, "--apply"]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied == preview | {"applied": True}
    assert [change["document_id"] for change in applied["held"]] == [doc]
    issuer_id = store.issuer_id("ACME")
    assert issuer_id is not None
    assert {(row["document_id"], row["currency"]) for row in store.admitted_facts(
        issuer_id, ["fin:revenue"]
    )} == {(doc, "USD"), (swiss, "CHF")}  # fmt: skip


def test_daily_repair_rebuilds_quarters_and_ratios_without_writing_a_readout(
    tmp_path: Path,
) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    end = "2026-06-30"
    doc = _keep_release(store, "quarter", _page(
        "Results", "Three Months Ended March 31, 2026 | Six Months Ended June 30, 2026",
        "Total revenue | 100,000 | 251,000",
    ))  # fmt: skip
    income = _keep_release(store, "income", _page(
        "Results", "Three Months Ended June 30, 2026", "Net income | 30,000",
    ))  # fmt: skip
    store.set_portfolio(["ACME"])
    issuer_id = store.issuer_id("ACME")
    assert issuer_id is not None
    _repair_revenue(store, doc, 100e6, period_end="2026-03-31", period_type="Q1")
    change = _repair_revenue(store, doc, 251e9, period_end=end, period_type="6M")
    extract.document(store, income)
    (old_q2,) = store.release_facts(issuer_id, (release.DERIVE_FORMULA,))
    ratio = calc.derive(store, "ACME", "net_margin@1", end, "Q2")
    assert not isinstance(ratio, calc.Failure)
    assert ratio[1].value == pytest.approx(100 * 30 / 250_900)
    readout = store.insert_one("artifacts", {
        "issuer_id": issuer_id, "kind": loop.KIND, "period_end": end,
        "body_md": f"Earlier readout [f:{old_q2['id']}]", "citations_json": "[]",
        "input_sha256": "original", "verification": "passed", "created_at": "2026-08-01",
    })  # fmt: skip
    store.commit()

    result = loop.daily(
        store, now=lambda: dt.datetime(2026, 11, 30), tracker=None, risk_source=None,
        root=tmp_path,
    )  # fmt: skip
    assert result["release_reread"]["read"]["ACME"]["replace"] == 1
    assert result["ratios"]["failed"] == {}
    assert all(
        row["status"] == "superseded" for row in store.facts_by_id([change, old_q2["id"], ratio[0]])
    )
    (q2,) = facts.get(store, "ACME", ["fin:revenue"], periods=[end], period_type="Q2").facts
    (margin,) = facts.get(store, "ACME", ["calc:net_margin"], periods=[end], period_type="Q2").facts
    assert q2.value == 151e6 and margin.value == pytest.approx(30 / 151 * 100)
    assert [row["id"] for row in store.artifacts_for(issuer_id, loop.KIND)] == [readout]
    artifact = store.artifact_by_id(readout)
    assert artifact is not None and artifact["body_md"] == f"Earlier readout [f:{old_q2['id']}]"
