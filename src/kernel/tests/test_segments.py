"""Segment history from XBRL instances and release tables (synthetic issuers; no network)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from kernel import (
    acquire,
    calc,
    extract,
    facts,
    geography,
    issuers,
    reader,
    segments,
    sweep,
    tables,
    thesis,
)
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


def _table(store: KernelStore, ticker: str) -> dict[str, dict[str, segments.Cell]]:
    """The revenue-by-segment history: member -> quarter end -> cell."""
    (table,) = [h for h in segments.history(store, ticker) if h.axis == "segment"]
    ends = [end for end, _ in table.periods]
    return {name: dict(zip(ends, cells, strict=True)) for name, cells in table.rows}


def _breaks(store: KernelStore, ticker: str) -> list[dict[str, Any]]:
    found = facts.get(store, ticker, [segments.BREAK]).facts
    return [b for f in found if (b := json.loads(f.text_value or ""))["kind"] != "withdrawn"]


def _pass(store: KernelStore, ticker: str) -> tuple[int, int]:
    """What the next extraction does after its own rows: (quarters derived, breaks written)."""
    issuer = store.issuer_id(ticker) or 0
    store.begin()
    done = segments.derive(store, issuer), segments.record_breaks(store, issuer)
    store.commit()
    return done


@pytest.mark.parametrize(
    "member",
    [
        "us-gaap:ReportableSegmentsMember",
        "us-gaap:ReportableSegmentMember",
        "us-gaap:ReportableSegmentAggregationBeforeOtherOperatingSegmentMember",
        "acme:OperatingSegmentMember",
    ],
)
def test_a_total_member_is_no_segment_in_either_number(member: str) -> None:
    content = _instance([
        ("Revenues", "2026-07-01", "2026-09-30", {SEG: member}, 16 * M),
        ("Revenues", "2026-07-01", "2026-09-30", {SEG: "acme:AlphaSegmentMember"}, 7 * M),
        ("Revenues", "2026-07-01", "2026-09-30", {SEG: member, GEO: "country:BR"}, 9 * M),
    ])  # fmt: skip
    rows = segments.instance_rows(
        content, issuer_id=1, document_id=1, fye_month=12, captured_at="t"
    )
    assert sorted(r["dims_json"] for r in rows) == [
        '{"geography": "Brazil"}',
        '{"segment": "Alpha"}',
    ]
    annual = _instance([
        ("Revenues", "2025-01-01", "2025-12-31", {SEG: member}, 40 * M),
        ("Revenues", "2025-01-01", "2025-12-31", {SEG: member, GEO: "country:BR"}, 40 * M),
    ])  # fmt: skip
    (area,) = geography.rows(geography.parse(annual), issuer_id=1, document_id=1)
    assert (area["dims_json"], area["value"]) == ('{"geography": "Brazil"}', 40 * M)


TOTAL = "us-gaap:ReportableSegmentMember"
WIDGET = {"srt:ProductOrServiceAxis": "acme:WidgetMember"}


def _before_the_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read filings as the kernel did when it took the singular total for a segment."""
    known = segments.TOTAL_MEMBERS - {"ReportableSegmentMember"}
    monkeypatch.setattr(segments, "TOTAL_MEMBERS", known)


def _widget(store: KernelStore, ticker: str) -> list[tuple[float | None, str | None]]:
    """The product history, whose one member is Widget: (value, note) per quarter."""
    (table,) = [h for h in segments.history(store, ticker) if h.axis == "product"]
    ((name, cells),) = table.rows
    assert name == "Widget"
    return [(c.value, c.note) for c in cells]


def test_totals_stored_as_a_segment_before_the_fix_are_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stored rows stay; the history leaves the total out, with no "removed" break where the
    filings read after the fix begin. A product's own figure wins over the one within the
    total, as in a new extraction, and a quarter derived across the fix uses it."""

    def with_total(filing: tuple[str, str, list[Any]]) -> tuple[str, str, list[Any]]:
        end, filed, points = filing
        extra: list[Any] = []
        for start, stop in sorted({(start, stop) for _, start, stop, _, _ in points}):
            months = int(stop[5:7]) - int(start[5:7]) + 1
            extra += [
                ("Revenues", start, stop, {SEG: TOTAL}, 1_000 * M),
                ("Revenues", start, stop, WIDGET, 10 * months * M),
                ("Revenues", start, stop, {SEG: TOTAL, **WIDGET}, 9 * months * M),
            ]
        return end, filed, [*points, *extra]

    store = KernelStore.create(tmp_path / "k.db")
    _before_the_fix(monkeypatch)
    _load(store, "ACME", [with_total(f) for f in FILINGS[:3]])
    assert "Reportable" in _table(store, "ACME")
    monkeypatch.undo()
    _load(store, "ACME", [with_total(f) for f in FILINGS[3:4]])
    assert set(_table(store, "ACME")) == {"Alpha", "Beta"}
    assert _widget(store, "ACME") == [(30 * M, None)] * 3 + [(30 * M, "derived")]
    assert _breaks(store, "ACME") == []

    found = facts.get(store, "ACME", [segments.REVENUE]).facts
    (q4,) = [
        f for f in found if json.loads(f.dims) == {"product": "Widget"} and f.period_type == "Q4"
    ]
    assert q4.value == 30 * M  # stored on the product's own basis, for every other reader
    (within,) = [
        f
        for f in found
        if json.loads(f.dims) == {"product": "Widget", "segment": "Reportable"}
        and f.period_type == "Q3"
    ]
    facts.override(store, within.fact_id, "pick", "the segment note's own figure")
    assert _widget(store, "ACME")[2][0] == 27 * M  # the owner can still choose it
    store.close()


def test_a_reported_figure_within_a_stored_total_beats_a_derived_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A filing that gives the product's quarter only within the total: a new extraction
    reads that reported figure, so the quarter derived from the year to date gives way."""
    store = KernelStore.create(tmp_path / "k.db")
    _before_the_fix(monkeypatch)
    _load(store, "ONLY", [
        ("2025-03-31", "2025-04-30T20:00:00+00:00",
         [("Revenues", "2025-01-01", "2025-03-31", WIDGET, 10 * M)]),
        ("2025-06-30", "2025-07-30T20:00:00+00:00",
         [("Revenues", "2025-01-01", "2025-06-30", WIDGET, 25 * M),
          ("Revenues", "2025-04-01", "2025-06-30", {SEG: TOTAL, **WIDGET}, 14 * M)]),
    ])  # fmt: skip
    stored = facts.get(store, "ONLY", [segments.REVENUE], period_type="Q2").facts
    assert {(f.kind, f.value) for f in stored} == {("reported", 14 * M), ("derived", 15 * M)}
    monkeypatch.undo()
    assert [value for value, _ in _widget(store, "ONLY")] == [10 * M, 14 * M]
    store.close()


def test_a_segment_that_shares_a_total_members_label_is_kept(tmp_path: Path) -> None:
    """``acme:OperatingMember`` is a segment; only its label is that of a total member."""
    store = KernelStore.create(tmp_path / "k.db")
    member = {
        SEG: "acme:OperatingMember",
        "srt:ConsolidationItemsAxis": "us-gaap:OperatingSegmentsMember",
    }
    _load(store, "OPER", [
        ("2025-09-30", "2025-10-30T20:00:00+00:00",
         [("Revenues", "2025-01-01", "2025-09-30", member, 30 * M)]),
        ("2025-12-31", "2026-02-10T20:00:00+00:00",
         [("Revenues", "2025-01-01", "2025-12-31", member, 42 * M)]),
    ])  # fmt: skip
    cell = _table(store, "OPER")["Operating"]["2025-12-31"]
    assert (cell.value, cell.note) == (12 * M, "derived")
    store.close()


def test_a_rejected_segment_figure_is_a_gap_everywhere(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    _load(store, "ACME", FILINGS[:4])
    got = _by(store, "ACME")
    q2 = got["2025-06-30", "Q2", "Beta"].fact_id
    facts.override(store, q2, "reject", "wrong context")
    beta = _table(store, "ACME")["Beta"]["2025-06-30"]
    assert beta == segments.Cell(None, note="rejected by the owner")
    # the year to date still gives the quarter, and Beta never left: no break
    assert _pass(store, "ACME") == (1, 0)
    assert _table(store, "ACME")["Beta"]["2025-06-30"].value == 55 * M
    assert _breaks(store, "ACME") == []

    # a quarter derived from a rejected year goes with it; the other member keeps its own
    year = got["2025-12-31", "FY", "Beta"].fact_id
    facts.override(store, year, "reject", "wrong context")
    shown = _table(store, "ACME")
    assert shown["Beta"]["2025-12-31"] == segments.Cell(None, note="not presented")
    assert shown["Alpha"]["2025-12-31"].value == 130 * M
    assert _pass(store, "ACME") == (0, 0)
    facts.override(store, year, "clear", "it was right")
    assert _table(store, "ACME")["Beta"]["2025-12-31"].value == 65 * M
    store.close()


def test_a_member_with_every_figure_rejected_is_no_member(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    _load(store, "ACME", [
        FILINGS[0],
        (*FILINGS[1][:2], [*FILINGS[1][2], _seg("2025-04-01", "2025-06-30", "Bogus", 9 * M)]),
    ])  # fmt: skip
    (added,) = _breaks(store, "ACME")
    assert added["after"] == ["Bogus"]
    facts.override(
        store, _by(store, "ACME")["2025-06-30", "Q2", "Bogus"].fact_id, "reject", "not a segment"
    )
    assert set(_table(store, "ACME")) == {"Alpha", "Beta"}
    assert _pass(store, "ACME") == (0, 1) and _breaks(store, "ACME") == []  # withdrawn
    store.close()


def test_owner_decisions_on_a_break_outlast_the_next_extraction(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    _load(store, "ACME", FILINGS)
    (rename,) = facts.get(store, "ACME", [segments.BREAK]).facts
    facts.override(store, rename.fact_id, "reject", "not a rename")
    assert _pass(store, "ACME") == (0, 0) and _breaks(store, "ACME") == []
    facts.override(store, rename.fact_id, "pick", "it is a rename after all")
    for key, fact in _by(store, "ACME").items():
        if key[2] == "Gamma":  # the figures behind it are gone; the pick stays
            facts.override(store, fact.fact_id, "reject", "test")
    assert _pass(store, "ACME")[1] == 0
    assert [b["kind"] for b in _breaks(store, "ACME")] == ["rename"]
    store.close()


def test_a_picked_figure_wins_the_segment_history(tmp_path: Path) -> None:
    """A pick can be the figure the extractor left out as a conflicting context."""
    store = KernelStore.create(tmp_path / "k.db")
    two = [
        _seg("2026-07-01", "2026-09-30", "Alpha", 120 * M),
        ("Revenues", "2026-07-01", "2026-09-30",
         {SEG: "acme:AlphaSegmentMember", "srt:ConsolidationItemsAxis": "us-gaap:OperatingSegmentsMember"},
         125 * M),
    ]  # fmt: skip
    _load(store, "PICK", [("2026-09-30", "2026-10-30T20:00:00+00:00", two)])
    assert _table(store, "PICK")["Alpha"]["2026-09-30"].value == 120 * M
    left_out = store.conn.execute("SELECT id FROM facts WHERE status = 'candidate'").fetchone()
    facts.override(store, int(left_out["id"]), "pick", "before eliminations")
    assert _table(store, "PICK")["Alpha"]["2026-09-30"].value == 125 * M
    store.close()


def test_sibling_dates_of_a_52_53_week_quarter_are_one_quarter(tmp_path: Path) -> None:
    """The first filing dates the quarter 09-27, the next year's comparative 09-30."""
    store = KernelStore.create(tmp_path / "k.db")
    _load(store, "WEEK", [
        ("2025-09-27", "2025-10-30T20:00:00+00:00",
         [_seg("2025-06-29", "2025-09-27", "Alpha", 100 * M)]),
        ("2026-09-30", "2026-10-30T20:00:00+00:00",
         [_seg("2026-07-01", "2026-09-30", "Alpha", 120 * M),
          _seg("2025-07-01", "2025-09-30", "Alpha", 100 * M)]),
    ])  # fmt: skip
    alpha = _table(store, "WEEK")["Alpha"]
    assert [c.value for c in alpha.values()] == [100 * M, 120 * M]
    store.close()


def test_a_break_at_conflicting_sibling_dates_is_stored_once(tmp_path: Path) -> None:
    """One filing gives two figures, days apart, for the quarter its new member joins."""
    store = KernelStore.create(tmp_path / "k.db")
    _load(store, "TWIN", [
        ("2025-06-30", "2025-07-30T20:00:00+00:00",
         [_seg("2025-04-01", "2025-06-30", "Alpha", 90 * M)]),
        ("2025-09-30", "2025-10-30T20:00:00+00:00",
         [_seg("2025-06-28", "2025-09-27", "Alpha", 100 * M),
          _seg("2025-06-28", "2025-09-27", "Beta", 50 * M),
          _seg("2025-07-01", "2025-09-30", "Alpha", 110 * M),
          _seg("2025-07-01", "2025-09-30", "Beta", 60 * M),
          _seg("2025-06-28", "2025-09-27", "Gamma", 5 * M)]),
    ])  # fmt: skip
    assert [b["after"] for b in _breaks(store, "TWIN")] == [["Beta", "Gamma"]]
    assert _pass(store, "TWIN") == (0, 0)
    store.close()


def test_a_rejected_area_leaves_the_geography_mix(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    points = [
        *ANNUAL,
        ("Revenues", "2025-01-01", "2025-12-31", {GEO: "acme:AmericasMember"}, 690 * M),
    ]
    _load(store, "AREA", [("2025-12-31", "2026-02-10T20:00:00+00:00", points)])
    mix = geography.mix(store, "AREA")
    assert mix is not None and set(mix["shares"]) == {"United States", "Brazil"}
    for fact in facts.get(store, "AREA", [geography.METRIC]).facts:
        if json.loads(fact.dims)["geography"] == "Brazil":
            facts.override(store, fact.fact_id, "reject", "wrong context")
    mix = geography.mix(store, "AREA")
    assert mix is not None and mix["shares"] == {"Americas": 1.0}
    assert geography.mix(store, "NONE") is None
    store.close()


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


def test_basis_break_proposal_one_off_segment_and_accounting_metadata(tmp_path: Path) -> None:
    """M-46 basis:break proposal, M-48 one-off FTC Matter without false break + ex-item thesis note,
    and M-49 accounting_standard / filing_regime + calc basis propagation."""
    store = KernelStore.create(tmp_path / "breaks.db")
    store.begin()
    iid = store.ensure_issuer("BKNG")
    store.ensure_metrics(
        [
            {"key": "fin:revenue", "family": "financial", "label": "revenue"},
            {"key": "calc:revenue_yoy", "family": "financial", "label": "revenue YoY"},
            *segments.METRIC_ROWS,
        ]
    )
    # 1. M-46: UBER-style business model change passage proposes candidate basis:break (idempotent)
    doc = store.insert_one(
        "documents",
        {
            "issuer_id": iid,
            "kind": "ir_transcript",
            "period_end": "2026-09-30",
            "fetched_at": "2026-11-01T00:00:00Z",
        },
    )
    pid = store.insert_one(
        "passages",
        {
            "document_id": doc,
            "kind": "transcript_turn",
            "speaker": "CFO",
            "locator_json": "{}",
            "text": "Our UK business model change created an 8 percentage point headwind to revenue.",
        },
    )
    store.index_passages(doc)
    assert sweep.propose_basis_breaks(store, iid) == 1
    assert sweep.propose_basis_breaks(store, iid) == 0  # idempotent
    prop = store.conn.execute(
        "SELECT id, status, reason_code, text_value FROM facts WHERE issuer_id = ? AND metric_key = ?",
        (iid, segments.BASIS_BREAK),
    ).fetchone()
    assert prop["status"] == "candidate" and prop["reason_code"] == "awaiting_owner_confirmation"
    assert "business model change" in prop["text_value"]
    # Candidate is not active until confirmed; once admitted, active_breaks returns it.
    assert segments.active_breaks(store, "BKNG") == []
    store.conn.execute("UPDATE facts SET status = 'admitted' WHERE id = ?", (int(prop["id"]),))
    active = segments.active_breaks(store, "BKNG", metric="fin:revenue")
    assert len(active) == 1 and active[0]["passage_id"] == pid

    # 2. M-48: One-off FTC Matter on product axis gets one_off=True and fires no false segment break
    prod = "srt:ProductOrServiceAxis"
    xbrl_q2 = _instance(
        [("Revenues", "2026-04-01", "2026-06-30", {prod: "bkng:AgencyMember"}, 7_000 * M)]
    )
    xbrl_q3 = _instance(
        [
            (
                "Revenues",
                "2026-07-01",
                "2026-09-30",
                {prod: "bkng:AgencyMember"},
                9_793 * M,
            ),
            (
                "Revenues",
                "2026-07-01",
                "2026-09-30",
                {prod: "bkng:FederalTradeCommissionMatterMember"},
                -900 * M,
            ),
        ]
    )
    d2 = store.insert_one(
        "documents",
        {
            "issuer_id": iid,
            "kind": "sec_xbrl_instance",
            "period_end": "2026-06-30",
            "filed_at": "2026-08-01",
            "fetched_at": "2026-08-01",
        },
    )
    d3 = store.insert_one(
        "documents",
        {
            "issuer_id": iid,
            "kind": "sec_xbrl_instance",
            "period_end": "2026-09-30",
            "filed_at": "2026-11-01",
            "fetched_at": "2026-11-01",
        },
    )
    r2 = segments.instance_rows(
        xbrl_q2, issuer_id=iid, document_id=d2, fye_month=12, captured_at="t"
    )
    r3 = segments.instance_rows(
        xbrl_q3, issuer_id=iid, document_id=d3, fye_month=12, captured_at="t"
    )
    ftc_row = next(r for r in r3 if "Federal Trade Commission" in r["dims_json"])
    assert json.loads(ftc_row["dims_json"])["one_off"] is True
    store.insert_rows("facts", [*r2, *r3])
    assert segments.record_breaks(store, iid) == 0  # one-off legal item is NOT a segment break

    # M-48 thesis note: reported YoY (-1.28%) decides the rule; ex-FTC (+8.7%) shows in Verdict.note
    store.insert_rows(
        "facts",
        [
            {
                "issuer_id": iid,
                "metric_key": "fin:revenue",
                "period_end": end,
                "period_type": pt,
                "dims_json": "{}",
                "value": val,
                "unit": "USD",
                "currency": "USD",
                "basis": "GAAP",
                "kind": "reported",
                "status": "admitted",
                "captured_at": "t",
            }
            for end, pt, val in (
                ("2025-06-30", "Q2", 6_500 * M),
                ("2026-06-30", "Q2", 7_000 * M),
                ("2025-09-30", "Q3", 9_008 * M),
                ("2026-09-30", "Q3", 8_893 * M),
            )
        ],
    )
    store.commit()
    # M-49: calc.derive propagates shared GAAP basis onto derived YoY row
    calc.derive(store, "BKNG", "revenue_yoy@1", "2026-09-30", "Q3")
    yoy_row = store.conn.execute(
        "SELECT basis, value FROM facts WHERE issuer_id = ? AND metric_key = 'calc:revenue_yoy' AND status = 'admitted'",
        (iid,),
    ).fetchone()
    assert yoy_row["basis"] == "GAAP" and yoy_row["value"] == pytest.approx(-1.2766, abs=0.05)

    rule = thesis.Rule(
        rule_id="universal_revenue_decline",
        kpi_name="Revenue YoY growth",
        comparator="lt",
        threshold=0.0,
        unit="percent",
        consecutive_periods=2,
        narrative="Revenue YoY growth below zero",
        soft=False,
    )
    verdict = thesis.judge(store, "BKNG", rule, "2026-09-30", {"calc": "revenue_yoy@1"})
    assert verdict.status == "watch"  # reported -1.28% decides
    assert verdict.note is not None and "ex one-off" in verdict.note and "+8.7% YoY" in verdict.note

    # M-49: store.set_issuer_accounting persists standard & filing regime
    store.begin()
    store.set_issuer_accounting(iid, accounting_standard="US-GAAP", filing_regime="10-K/10-Q")
    store.commit()
    meta = store.conn.execute(
        "SELECT accounting_standard, filing_regime FROM issuers WHERE id = ?", (iid,)
    ).fetchone()
    assert (meta["accounting_standard"], meta["filing_regime"]) == ("US-GAAP", "10-K/10-Q")
    store.close()


def test_xbrl_instance_company_totals_fallback_fills_only_missing_companyfacts(
    tmp_path: Path,
) -> None:
    """M-59: undimensioned XBRL instance totals fill periods missing from SEC companyfacts
    (e.g. FY 2025 for TSM/NU) without overwriting existing companyfacts rows."""
    from kernel import acquire, extract

    xbrl = (
        b'<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"'
        b' xmlns:ifrs-full="http://xbrl.ifrs.org/taxonomy/2023-03-23/ifrs-full">'
        b'<xbrli:context id="c24"><xbrli:entity><xbrli:identifier scheme="x">1</xbrli:identifier>'
        b"</xbrli:entity><xbrli:period><xbrli:startDate>2024-01-01</xbrli:startDate>"
        b"<xbrli:endDate>2024-12-31</xbrli:endDate></xbrli:period></xbrli:context>"
        b'<xbrli:context id="c25"><xbrli:entity><xbrli:identifier scheme="x">1</xbrli:identifier>'
        b"</xbrli:entity><xbrli:period><xbrli:startDate>2025-01-01</xbrli:startDate>"
        b"<xbrli:endDate>2025-12-31</xbrli:endDate></xbrli:period></xbrli:context>"
        b'<xbrli:unit id="u"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>'
        b'<ifrs-full:Revenue contextRef="c24" unitRef="u">1000000000</ifrs-full:Revenue>'
        b'<ifrs-full:Revenue contextRef="c25" unitRef="u">1250000000</ifrs-full:Revenue>'
        b"</xbrli:xbrl>"
    )
    store = KernelStore.create(tmp_path / "m59.db")
    store.begin()
    iid = store.ensure_issuer("NU")
    store.ensure_metrics([{"key": "fin:revenue", "family": "financial", "label": "revenue"}])
    # FY 2024 already exists from companyfacts; FY 2025 is missing.
    store.insert_one(
        "facts",
        {
            "issuer_id": iid,
            "metric_key": "fin:revenue",
            "period_end": "2024-12-31",
            "period_type": "FY",
            "dims_json": "{}",
            "value": 999_000_000.0,
            "unit": "USD",
            "currency": "USD",
            "basis": "IFRS",
            "kind": "reported",
            "extractor": extract.COMPANYFACTS_EXTRACTOR,
            "status": "admitted",
            "captured_at": "2025-03-01",
        },
    )
    store.commit()
    stored = acquire.store_bytes(
        store,
        ticker="NU",
        source="sec_edgar",
        kind="sec_xbrl_instance",
        url="https://sec.gov/nu2025.xml",
        content=xbrl,
        period_end="2025-12-31",
        filed_at="2026-03-01",
    )
    assert stored.document_id is not None
    extract.document(store, stored.document_id)
    rows = store.conn.execute(
        "SELECT period_end, value, extractor FROM facts "
        "WHERE issuer_id = ? AND metric_key = 'fin:revenue' ORDER BY period_end",
        (iid,),
    ).fetchall()
    assert [(r["period_end"], r["value"], r["extractor"]) for r in rows] == [
        ("2024-12-31", 999_000_000.0, extract.COMPANYFACTS_EXTRACTOR),
        ("2025-12-31", 1_250_000_000.0, segments.TOTALS_EXTRACTOR),
    ]
    store.close()


def test_basis_breaks_skip_pharma_gtn_rebates_and_one_off_dedupes_spans(tmp_path: Path) -> None:
    """Pharma gross-to-net rebate commentary proposes zero basis breaks; accounting recognition
    shifts still propose one. one_off_revenue deduplicates overlapping Q3 and 9M rows."""
    from kernel import sweep

    store = KernelStore.create(tmp_path / "post_audit.db")
    store.begin()
    nvo = store.ensure_issuer("NVO")
    bkng = store.ensure_issuer("BKNG")
    store.ensure_metrics(
        [
            {"key": "segment:revenue", "family": "financial", "label": "segment revenue"},
            *segments.METRIC_ROWS,
        ]
    )
    doc_nvo = store.insert_one(
        "documents",
        {
            "issuer_id": nvo,
            "kind": "ir_transcript",
            "period_end": "2026-06-30",
            "fetched_at": "2026-08-01T00:00:00Z",
        },
    )
    store.insert_rows(
        "passages",
        [
            {
                "document_id": doc_nvo,
                "kind": "transcript_turn",
                "speaker": "CFO",
                "locator_json": "{}",
                "text": "Sales were positively impacted by gross-to-net sales adjustments related to prior years.",
            },
            {
                "document_id": doc_nvo,
                "kind": "transcript_turn",
                "speaker": "CFO",
                "locator_json": "{}",
                "text": "We changed our Ozempic gross-to-net adjustments estimate this quarter.",
            },
        ],
    )
    store.index_passages(doc_nvo)
    assert sweep.propose_basis_breaks(store, nvo) == 0

    doc_shift = store.insert_one(
        "documents",
        {
            "issuer_id": nvo,
            "kind": "ir_transcript",
            "period_end": "2026-09-30",
            "fetched_at": "2026-11-01T00:00:00Z",
        },
    )
    store.insert_one(
        "passages",
        {
            "document_id": doc_shift,
            "kind": "transcript_turn",
            "speaker": "CFO",
            "locator_json": "{}",
            "text": "We transitioned from gross-to-net revenue recognition on marketplace fees.",
        },
    )
    store.index_passages(doc_shift)
    assert sweep.propose_basis_breaks(store, nvo) == 1

    dims = json.dumps({"one_off": True, "product": "Federal Trade Commission Matter"})
    id_9m = store.insert_one(
        "facts",
        {
            "issuer_id": bkng,
            "metric_key": "segment:revenue",
            "period_end": "2026-09-30",
            "period_type": "9M",
            "dims_json": dims,
            "value": -900_000_000.0,
            "unit": "USD",
            "currency": "USD",
            "kind": "reported",
            "extractor": "kernel.segments",
            "status": "admitted",
            "captured_at": "2026-11-01T00:00:00Z",
        },
    )
    id_q3 = store.insert_one(
        "facts",
        {
            "issuer_id": bkng,
            "metric_key": "segment:revenue",
            "period_end": "2026-09-30",
            "period_type": "Q3",
            "dims_json": dims,
            "value": -900_000_000.0,
            "unit": "USD",
            "currency": "USD",
            "kind": "reported",
            "extractor": "kernel.segments",
            "status": "admitted",
            "captured_at": "2026-11-01T00:00:00Z",
        },
    )
    store.commit()

    deduped = segments.one_off_revenue(store, "BKNG", "2026-09-30")
    assert deduped == [("Federal Trade Commission Matter", -900_000_000.0, f"[f:{id_q3}]")]
    explicit_9m = segments.one_off_revenue(store, "BKNG", "2026-09-30", period_type="9M")
    assert explicit_9m == [("Federal Trade Commission Matter", -900_000_000.0, f"[f:{id_9m}]")]
    store.close()
