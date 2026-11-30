"""Segment history from XBRL instances and release tables (synthetic issuers; no network)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from kernel import acquire, extract, facts, geography, issuers, reader, segments, tables
from kernel.store import KernelStore

SEG = "us-gaap:StatementBusinessSegmentsAxis"
GEO = "srt:StatementGeographicalAxis"


def _instance(points: list[tuple[str, str, str, dict[str, str], float]]) -> bytes:
    """An XBRL instance: (concept, start, end, {axis: member}, value) per fact, in USD."""
    contexts: list[str] = []
    body: list[str] = []
    for i, (concept, start, end, members, value) in enumerate(points):
        dims = "".join(
            f'<xbrldi:explicitMember dimension="{a}">{m}</xbrldi:explicitMember>'
            for a, m in members.items()
        )
        segment = f"<xbrli:segment>{dims}</xbrli:segment>" if dims else ""
        contexts.append(
            f'<xbrli:context id="c{i}"><xbrli:entity><xbrli:identifier scheme="x">1'
            f"</xbrli:identifier>{segment}</xbrli:entity><xbrli:period>"
            f"<xbrli:startDate>{start}</xbrli:startDate><xbrli:endDate>{end}</xbrli:endDate>"
            "</xbrli:period></xbrli:context>"
        )
        body.append(
            f'<us-gaap:{concept} id="f{i}" contextRef="c{i}" unitRef="usd" decimals="-6">'
            f"{value:.0f}</us-gaap:{concept}>"
        )
    return (
        '<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" '
        'xmlns:xbrldi="http://xbrl.org/2006/xbrldi" '
        'xmlns:us-gaap="http://fasb.org/us-gaap/2025">'
        + "".join(contexts)
        + '<xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>'
        + "".join(body)
        + "</xbrli:xbrl>"
    ).encode()


def _seg(
    start: str, end: str, member: str, value: float
) -> tuple[str, str, str, dict[str, str], float]:
    return ("Revenues", start, end, {SEG: f"acme:{member}SegmentMember"}, value)


M = 1_000_000
FILINGS: list[tuple[str, str, list[tuple[str, str, str, dict[str, str], float]]]] = [
    ("2025-03-31", "2025-04-30T20:00:00+00:00", [
        _seg("2025-01-01", "2025-03-31", "Alpha", 100 * M),
        _seg("2025-01-01", "2025-03-31", "Beta", 50 * M),
        # the same figure again with "all segments" beside it is one fact
        ("Revenues", "2025-01-01", "2025-03-31",
         {SEG: "acme:AlphaSegmentMember", "srt:ConsolidationItemsAxis": "us-gaap:OperatingSegmentsMember"},
         100 * M),
        ("Revenues", "2025-01-01", "2025-03-31", {}, 150 * M),  # consolidated: not a segment
    ]),
    ("2025-06-30", "2025-07-30T20:00:00+00:00", [
        _seg("2025-04-01", "2025-06-30", "Alpha", 110 * M),
        _seg("2025-04-01", "2025-06-30", "Beta", 55 * M),
        _seg("2025-01-01", "2025-06-30", "Alpha", 210 * M),
        _seg("2025-01-01", "2025-06-30", "Beta", 105 * M),
    ]),
    ("2025-09-30", "2025-10-30T20:00:00+00:00", [
        _seg("2025-07-01", "2025-09-30", "Alpha", 120 * M),
        _seg("2025-07-01", "2025-09-30", "Beta", 60 * M),
        _seg("2025-01-01", "2025-09-30", "Alpha", 330 * M),
        _seg("2025-01-01", "2025-09-30", "Beta", 165 * M),
    ]),
    ("2025-12-31", "2026-02-10T20:00:00+00:00", [  # a 10-K gives the year only
        _seg("2025-01-01", "2025-12-31", "Alpha", 460 * M),
        _seg("2025-01-01", "2025-12-31", "Beta", 230 * M),
        ("Revenues", "2025-01-01", "2025-12-31", {GEO: "country:US"}, 690 * M),
    ]),
    ("2026-03-31", "2026-04-30T20:00:00+00:00", [  # Beta is now called Gamma
        _seg("2026-01-01", "2026-03-31", "Alpha", 140 * M),
        _seg("2026-01-01", "2026-03-31", "Gamma", 70 * M),
        _seg("2025-01-01", "2025-03-31", "Alpha", 100 * M),
        _seg("2025-01-01", "2025-03-31", "Gamma", 50 * M),
    ]),
]  # fmt: skip


def _load(store: KernelStore, ticker: str, filings: list[Any]) -> None:
    store.begin()
    store.set_fiscal_year_end(store.ensure_issuer(ticker), "1231")
    for i, (end, filed, points) in enumerate(filings):
        got = acquire.store_bytes(
            store,
            ticker=ticker,
            source="sec_edgar",
            kind=acquire.INSTANCE_KIND,
            url=f"https://www.sec.gov/Archives/{ticker}/{i}/report_htm.xml",
            content=_instance(points),
            period_end=end,
            filed_at=filed,
            accession=f"0000-{i}",
        )
        assert got.document_id is not None
        done = extract.document(store, got.document_id)
        assert done.status == "extracted"
    store.commit()


def _by(store: KernelStore, ticker: str) -> dict[tuple[str, str, str], facts.ResolvedFact]:
    return {
        (f.period_end, f.period_type or "", json.loads(f.dims).get("segment", "")): f
        for f in facts.get(store, ticker, [segments.REVENUE]).facts
        if "segment" in json.loads(f.dims) and len(json.loads(f.dims)) == 1
    }


def test_instance_figures_quarters_from_year_to_date_and_a_rename_break(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    _load(store, "ACME", FILINGS)
    got = _by(store, "ACME")
    q1 = got["2025-03-31", "Q1", "Alpha"]
    assert q1.value == 100 * M and q1.kind == "reported" and q1.currency == "USD"
    assert q1.agreement != "conflict"  # the "all segments" context is the same figure
    assert q1.agreement == "agree"  # the 2026 filing presents it again, as Gamma's comparative
    assert json.loads(q1.locator or "")["context"] == "c2"
    raw = [
        str(r["raw_label"])
        for r in store.admitted_facts(store.issuer_id("ACME") or 0, [segments.REVENUE])
    ]
    assert f"us-gaap:Revenues [{SEG}=acme:AlphaSegmentMember]" in raw
    assert got["2025-06-30", "Q2", "Alpha"].kind == "reported"  # never derived over a report
    q4 = got["2025-12-31", "Q4", "Alpha"]
    assert (q4.value, q4.kind, q4.formula_id) == (130 * M, "derived", segments.DERIVE_FORMULA)
    assert got["2025-12-31", "Q4", "Beta"].value == 65 * M
    rows = store.admitted_facts(store.issuer_id("ACME") or 0, [segments.REVENUE])
    assert not any(json.loads(str(r["dims_json"])) == {} for r in rows)  # consolidated left out

    (rename,) = [
        f
        for f in facts.get(store, "ACME", [segments.BREAK]).facts
        if json.loads(f.dims) == {"axis": "segment", "metric": segments.REVENUE}
    ]
    assert rename.period_end == "2026-03-31"
    assert json.loads(rename.text_value or "") == {
        "kind": "rename",
        "before": ["Beta"],
        "after": ["Gamma"],
    }
    # extracting again changes nothing (no duplicate derived rows or breaks)
    store.begin()
    assert segments.derive(store, store.issuer_id("ACME") or 0) == 0
    assert segments.record_breaks(store, store.issuer_id("ACME") or 0) == 0
    store.commit()

    (table,) = [h for h in segments.history(store, "ACME") if h.axis == "segment"]
    assert [p[0] for p in table.periods] == [
        "2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31", "2026-03-31",
    ]  # fmt: skip
    rows = dict(table.rows)
    assert [c.value for c in rows["Gamma"]] == [50 * M, 55 * M, 60 * M, 65 * M, 70 * M]
    assert [c.note for c in rows["Gamma"]][1:4] == ["as Beta"] * 3
    assert rows["Alpha"][3].note == "derived" and "Beta" not in rows
    assert "2026-03-31" in table.breaks
    store.close()


def test_a_member_a_filing_does_not_present_is_unavailable_not_zero(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    filing = [
        _seg("2026-07-01", "2026-09-30", "Alpha", 120 * M),
        _seg("2026-07-01", "2026-09-30", "Beta", 30 * M),
        _seg("2025-07-01", "2025-09-30", "Alpha", 100 * M),  # Beta is new this year
    ]
    _load(store, "ZETA", [("2026-09-30", "2026-10-30T20:00:00+00:00", filing)])
    (table,) = segments.history(store, "ZETA")
    beta = dict(table.rows)["Beta"]
    assert beta[0] == segments.Cell(None, note="not presented") and beta[1].value == 30 * M
    html = reader.company(store, "ZETA", tmp_path)
    section = html[html.index("Segment history") :]
    assert "unavailable" in section and "30.0M" in section and ">0<" not in section
    store.close()


def test_a_filing_that_moves_figures_between_members_is_a_recast_break(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    first = [
        _seg("2025-07-01", "2025-09-30", "Alpha", 100 * M),
        _seg("2025-07-01", "2025-09-30", "Beta", 50 * M),
    ]
    later = [
        _seg("2026-07-01", "2026-09-30", "Alpha", 130 * M),
        _seg("2026-07-01", "2026-09-30", "Beta", 40 * M),
        _seg("2025-07-01", "2025-09-30", "Alpha", 90 * M),  # 10 moved from Alpha to Beta
        _seg("2025-07-01", "2025-09-30", "Beta", 60 * M),
    ]
    older = [
        _seg("2025-04-01", "2025-06-30", "Alpha", 95 * M),
        _seg("2025-04-01", "2025-06-30", "Beta", 45 * M),
    ]
    _load(store, "RECA", [
        ("2025-06-30", "2025-07-30T20:00:00+00:00", older),
        ("2025-09-30", "2025-10-30T20:00:00+00:00", first),
        ("2026-09-30", "2026-10-30T20:00:00+00:00", later),
    ])  # fmt: skip
    (found,) = facts.get(store, "RECA", [segments.BREAK]).facts
    assert json.loads(found.text_value or "")["kind"] == "recast"
    assert found.period_end == "2025-09-30"  # the first quarter on the new basis; Q2 is not
    restated = _by(store, "RECA")["2025-09-30", "Q3", "Alpha"]
    assert restated.value == 90 * M and restated.agreement == "conflict"
    store.close()


def test_a_q4_across_a_later_recast_is_unavailable_in_any_extraction_order(
    tmp_path: Path,
) -> None:
    q3 = [
        _seg("2025-07-01", "2025-09-30", "Alpha", 100 * M),
        _seg("2025-01-01", "2025-09-30", "Alpha", 300 * M),
        _seg("2025-01-01", "2025-09-30", "Beta", 150 * M),
    ]
    year = [
        _seg("2025-01-01", "2025-12-31", "Alpha", 410 * M),
        _seg("2025-01-01", "2025-12-31", "Beta", 200 * M),
    ]
    recast = [  # next year's 10-Q moves 20 of last year's nine months from Alpha to Beta
        _seg("2026-07-01", "2026-09-30", "Alpha", 120 * M),
        _seg("2026-01-01", "2026-09-30", "Alpha", 350 * M),
        _seg("2026-01-01", "2026-09-30", "Beta", 160 * M),
        _seg("2025-01-01", "2025-09-30", "Alpha", 280 * M),
        _seg("2025-01-01", "2025-09-30", "Beta", 170 * M),
    ]
    store = KernelStore.create(tmp_path / "k.db")
    _load(store, "LATE", [  # newest first, as a backfill reads EDGAR's list
        ("2026-09-30", "2026-10-30T20:00:00+00:00", recast),
        ("2025-12-31", "2026-02-10T20:00:00+00:00", year),
        ("2025-09-30", "2025-10-30T20:00:00+00:00", q3),
    ])  # fmt: skip
    (table,) = segments.history(store, "LATE")
    q4 = [p for p, _ in table.periods].index("2025-12-31")
    alpha = dict(table.rows)["Alpha"][q4]
    assert alpha.value is None and alpha.note == "the shorter span was recast after the year"
    store.close()


def test_two_axis_contexts_and_member_labels() -> None:
    content = _instance([
        ("Revenues", "2026-07-01", "2026-09-30",
         {SEG: "acme:AlphaSegmentMember", "srt:ProductOrServiceAxis": "acme:WidgetsMember"}, 7 * M),
        ("Revenues", "2026-07-01", "2026-09-30", {"acme:LegalEntityAxis": "acme:SubMember"}, 1 * M),
        ("Revenues", "2026-07-01", "2026-09-30", {GEO: "country:BR"}, 9 * M),
    ])  # fmt: skip
    rows = segments.instance_rows(
        content, issuer_id=1, document_id=1, fye_month=12, captured_at="t"
    )
    assert sorted(r["dims_json"] for r in rows) == [
        '{"geography": "Brazil"}',
        '{"product": "Widgets", "segment": "Alpha"}',
    ]
    assert segments.label("acme:CountryOfMexicoMember") == "Mexico"
    assert segments.label("acme:ComputeAndNetworkingSegmentMember") == "Compute And Networking"


RELEASE = """<html><body><p>Sales by product (in millions)</p>
<table>
<tr><td></td><td>Three months ended September 30, 2026</td><td>Three months ended September 30, 2025</td></tr>
<tr><td>Widgets</td><td>1,200</td><td>1,000</td></tr>
<tr><td>Gadgets</td><td>300</td><td>250</td></tr>
<tr><td>Total sales</td><td>1,500</td><td>1,250</td></tr>
</table></body></html>"""


def test_release_tables_the_issuer_names(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = [{"axis": "product", "section": "sales by product", "skip": "^total sales$"}]

    def named(ticker: str) -> list[dict[str, str]]:
        return spec

    monkeypatch.setattr(issuers, "segment_tables", named)
    parsed = tables.parse(RELEASE)
    rows = segments.table_rows(
        parsed, [1] * len(parsed), ticker="ZETA", issuer_id=1, document_id=1,
        captured_at="t", fye_month=12,
    )  # fmt: skip
    got = {(json.loads(r["dims_json"])["product"], r["period_end"]): r["value"] for r in rows}
    assert got == {
        ("Widgets", "2026-09-30"): 1_200 * M,
        ("Widgets", "2025-09-30"): 1_000 * M,
        ("Gadgets", "2026-09-30"): 300 * M,
        ("Gadgets", "2025-09-30"): 250 * M,
    }
    assert {r["period_type"] for r in rows} == {"Q3"}


def test_sec_instances_fetch_each_inline_report_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    submissions = {
        "fiscalYearEnd": "1231",
        "filings": {
            "recent": {
                "form": ["10-Q", "8-K", "10-Q", "10-K"],
                "reportDate": ["2026-09-30", "2026-10-30", "2026-06-30", "2023-12-31"],
                "primaryDocument": ["q3.htm", "r.htm", "q2.htm", "k.htm"],
                "isInlineXBRL": [1, 1, 0, 1],
                "accessionNumber": ["0001-26-1", "0001-26-2", "0001-26-3", "0001-24-1"],
                "acceptanceDateTime": ["2026-10-30T20:00:00.000Z"] * 4,
            }
        },
    }
    asked: list[str] = []

    def fake_get(url: str) -> bytes:
        asked.append(url)
        return json.dumps(submissions).encode() if "submissions" in url else b"<xbrl/>"

    monkeypatch.setattr(acquire, "_get", fake_get)
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    (got,) = acquire.sec_instances(store, ticker="ACME", since="2025-01-01", cik="1")
    assert got.document_id is not None
    assert asked[-1] == "https://www.sec.gov/Archives/edgar/data/1/0001261/q3_htm.xml"
    assert acquire.sec_instances(store, ticker="ACME", since="2025-01-01", cik="1") == []
    store.commit()
    store.close()


def test_fiscal_year_end_month_of_a_52_53_week_year(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    early, late = store.ensure_issuer("EARL"), store.ensure_issuer("LATE")
    store.set_fiscal_year_end(early, "1101")  # the Sunday nearest October 31
    store.set_fiscal_year_end(late, "0128")
    store.commit()
    assert store.fiscal_year_end_month(early) == 10
    assert store.fiscal_year_end_month(late) == 1
    store.close()


# a 10-K: the year by segment and by area, and consolidated revenue
ANNUAL: list[tuple[str, str, str, dict[str, str], float]] = [
    _seg("2025-01-01", "2025-12-31", "Alpha", 460 * M),
    _seg("2025-01-01", "2025-12-31", "Beta", 230 * M),
    ("Revenues", "2025-01-01", "2025-12-31", {GEO: "country:US"}, 500 * M),
    ("Revenues", "2025-01-01", "2025-12-31", {GEO: "country:BR"}, 190 * M),
    ("Revenues", "2025-01-01", "2025-12-31", {}, 690 * M),
]


@pytest.mark.parametrize("first", ["extract", "sync", "segments_only", "geography_only"])
def test_segments_and_geography_share_one_instance_in_either_order(
    tmp_path: Path, first: str
) -> None:
    """``acquire.sec_instances`` + ``extract.document`` and ``geography.sync`` keep the same
    instance; whichever runs first, the other's facts still arrive. ``*_only`` is a document
    stored with one side missing (the earlier extractors): the next pass fills the gap."""
    store = KernelStore.create(tmp_path / "k.db")
    _load(store, "OMNI", FILINGS[:3])  # Q1-Q3, so the 10-K's year gives Q4
    report = "https://www.sec.gov/Archives/OMNI/9/omni-20251231.htm"
    content = _instance(ANNUAL)
    store.begin()
    acquire.store_bytes(
        store, ticker="OMNI", source="sec_edgar", kind="sec_annual_report", url=report,
        content=b"10-K", period_end="2025-12-31", filed_at="2026-02-10", accession="0000-9",
    )  # fmt: skip

    def keep() -> int:
        got = acquire.store_bytes(
            store, ticker="OMNI", source="sec_edgar", kind=acquire.INSTANCE_KIND,
            url=acquire.instance_url(report), content=content, period_end="2025-12-31",
            filed_at="2026-02-10", accession="0000-9",
        )  # fmt: skip
        assert got.document_id is not None
        return got.document_id

    def fetched(url: str) -> bytes:
        return content

    issuer = store.issuer_id("OMNI") or 0
    if first == "sync":
        store.commit()
        assert geography.sync(store, ["OMNI"], get=fetched)["facts"] == 2
        store.begin()
    elif first == "extract":
        extract.document(store, keep())
    elif first == "segments_only":
        store.insert_rows("facts", segments.instance_rows(
            content, issuer_id=issuer, document_id=keep(), fye_month=12, captured_at="t",
        ))  # fmt: skip
    else:
        store.insert_rows(
            "facts", geography.rows(geography.parse(content), issuer_id=issuer, document_id=keep())
        )
    store.commit()

    def never(url: str) -> bytes:
        raise AssertionError(f"fetched {url} again")

    geography.sync(store, ["OMNI"], get=never)  # the daily pass fills either missing side
    doc = store.document_by_url(acquire.instance_url(report))
    assert doc is not None and extract.document(store, int(doc["id"])).status == "reused"
    mix = geography.mix(store, "OMNI")
    assert mix is not None and mix["shares"] == {
        "United States": pytest.approx(500 / 690),
        "Brazil": pytest.approx(190 / 690),
    }
    q4 = _by(store, "OMNI")["2025-12-31", "Q4", "Alpha"]
    assert (q4.value, q4.kind) == (130 * M, "derived")  # 460 - 330
    assert len(store.admitted_facts(issuer, [geography.METRIC])) == 2  # never twice
    store.close()
