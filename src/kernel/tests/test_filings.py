"""Filing sections by regime: 10-K/10-Q, 20-F/6-K, 40-F/6-K and issuers outside SEC, the 40-F
exhibits that hold a Canadian issuer's text, and the plain wording of code-written sections.
Synthetic filings; no network, no LLM."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
import requests

from kernel import acquire, dcf, drivers, extract, filings, loop, research, thesis, valuation
from kernel.store import KernelStore

YEAR, QUARTER = "2025-12-31", "2026-09-30"
DAY = dt.date(2026, 12, 24)
Rows = Sequence[tuple[dict[str, str], str]]  # (locator, text)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME"}])
    kernel.commit()
    yield kernel
    kernel.close()


def prose(topic: str) -> str:
    return f"{topic} matters to the company and to the customers that it serves each year. " * 4


def item(part: str, number: str, text: str, title: str = "") -> tuple[dict[str, str], str]:
    return {"part": part, "item": number, "title": title}, text


def plain(*texts: str) -> Rows:
    return [({}, text) for text in texts]


def file(
    store: KernelStore, kind: str, end: str | None, rows: Rows, url: str = "", passage: str = "text"
) -> int:
    document_id = store.insert_one(
        "documents", {"issuer_id": 1, "kind": kind, "period_end": end, "url": url}
    )
    store.insert_rows(
        "passages",
        [
            {
                "document_id": document_id,
                "kind": passage,
                "locator_json": json.dumps(locator),
                "text": text,
            }
            for locator, text in rows
        ],
    )
    store.commit()
    return document_id


def texts(routed: filings.RoutedFiling, slot: str) -> list[str]:
    return [entry["text"] for entry in routed.sections.get(slot, [])]


def test_one_table_serves_research_and_the_sweep() -> None:
    assert filings.SWEEP_SECTIONS == {
        ("10-K", "I", "1A"): "risk factors",
        ("10-K", "II", "7"): "MD&A",
        ("20-F", "I", "3"): "risk factors",
        ("20-F", "I", "5"): "MD&A",
        ("10-Q", "II", "1A"): "risk factors",
        ("10-Q", "I", "2"): "MD&A",
    }
    assert filings.form_layout({("I", "1A")}, filings.ANNUAL) == "10-K"
    assert filings.form_layout({("I", "1"), ("I", "5")}, filings.ANNUAL) == "20-F"
    assert filings.form_layout({("I", "2")}, filings.QUARTERLY) == "10-Q"


def test_10k_and_a_later_10q_keep_the_first_passages_of_each_item(store: KernelStore) -> None:
    file(
        store,
        filings.ANNUAL,
        YEAR,
        [
            item("I", "1", "We sell widgets."),
            *(item("I", "1A", f"Risk {n}.") for n in range(14)),
            item("I", "4", "Mine safety: not applicable."),
            item("II", "7", "Sales rose."),
        ],
    )
    file(
        store,
        filings.QUARTERLY,
        QUARTER,
        [item("I", "2", "The quarter grew."), item("II", "1A", "A new risk.")],
    )
    file(store, filings.EARNINGS, QUARTER, plain(prose("The release")))
    routed = filings.route_research(store, 1)
    assert (routed.regime, routed.annual_form, routed.period_end) == ("10-K/10-Q", "10-K", QUARTER)
    assert texts(routed, "business") == ["We sell widgets."]
    assert texts(routed, "risk_factors") == [f"Risk {n}." for n in range(12)]
    assert texts(routed, "annual_mdna") == ["Sales rose."]
    assert texts(routed, "quarter_mdna") == ["The quarter grew."]
    assert texts(routed, "quarter_risk_factors") == ["A new risk."]
    assert [s["kind"] for s in routed.sources] == [filings.ANNUAL, filings.QUARTERLY]
    assert routed.gaps == []


def test_a_10q_older_than_the_annual_report_is_left_out(store: KernelStore) -> None:
    file(store, filings.QUARTERLY, "2025-09-30", [item("I", "2", "An old quarter.")])
    file(store, filings.ANNUAL, YEAR, [item("I", "1", "We sell widgets.")])
    routed = filings.route_research(store, 1)
    assert "quarter_mdna" not in routed.sections and routed.period_end == YEAR
    assert "10-K annual mdna: section not located in the stored text" in routed.gaps


TWENTY_F = [
    item("I", "1", "Identity of Directors: not applicable."),
    item("I", "3", "A. [Reserved] B. Capitalization: not applicable."),
    item("I", "3", "D. Risk Factors. Our credit losses may rise."),
    item("I", "3", "Interest rates may move against us."),
    item("I", "4", "We are a digital bank."),
    item("I", "5", "Revenue grew with customers."),
]


@pytest.mark.parametrize("stored", ["20-F/6-K", None])
def test_20f_items_and_the_newest_6k(store: KernelStore, stored: str | None) -> None:
    if stored:
        store.set_issuer_accounting(1, filing_regime=stored)
    file(store, filings.ANNUAL, YEAR, TWENTY_F)
    file(store, filings.EARNINGS, "2026-06-30", plain(prose("The June quarter")))
    release = file(
        store,
        filings.EARNINGS,
        QUARTER,
        plain("Q3 2026", "Revenue 4,123 3,812 8% Net income 612 540 13% " * 9, prose("Credit")),
    )
    table = {"document_id": release, "kind": "table", "locator_json": "{}", "text": prose("Table")}
    store.insert_rows("passages", [table])
    routed = filings.route_research(store, 1)
    assert (routed.regime, routed.annual_form) == ("20-F/6-K", "20-F")
    assert texts(routed, "business") == ["We are a digital bank."]  # never Item 1
    assert texts(routed, "risk_factors") == [row[1] for row in TWENTY_F[2:4]]
    assert texts(routed, "annual_mdna") == ["Revenue grew with customers."]
    assert texts(routed, "quarter_mdna") == [prose("Credit")]  # no header, no table
    assert routed.period_end == QUARTER and routed.sources[-1]["id"] == release
    assert "Identity of Directors" not in json.dumps(routed.sections)


def test_a_6k_of_the_annual_quarter_adds_no_quarter(store: KernelStore) -> None:
    file(store, filings.ANNUAL, YEAR, TWENTY_F)
    file(store, filings.EARNINGS, YEAR, plain(prose("The fourth quarter")))
    routed = filings.route_research(store, 1)
    assert "quarter_mdna" not in routed.sections and routed.period_end == YEAR


def test_an_old_20f_is_read_as_one_after_a_move_to_10q(store: KernelStore) -> None:
    store.set_issuer_accounting(1, filing_regime="10-K/10-Q")
    file(store, filings.ANNUAL, YEAR, TWENTY_F)
    file(store, filings.QUARTERLY, QUARTER, [item("I", "2", "The quarter grew.")])
    routed = filings.route_research(store, 1)
    assert routed.annual_form == "20-F" and texts(routed, "business") == ["We are a digital bank."]
    assert texts(routed, "quarter_mdna") == ["The quarter grew."]


@pytest.mark.parametrize("dash", ["—", " \N{EN DASH} "])
def test_20f_business_starts_at_its_overview_and_not_its_history(
    store: KernelStore, dash: str
) -> None:
    history = f"A. History. See “B. Business Overview{dash}Our Bank”. {prose('The merger')}"
    overview = f"B. Business Overview {prose('Digital banking')}"
    items = [item("I", "4", text) for text in (history, overview, prose("Lending"))]
    file(store, filings.ANNUAL, YEAR, [*items, item("I", "5", "Revenue grew.")])
    assert texts(filings.route_research(store, 1), "business") == [overview, prose("Lending")]


@pytest.mark.parametrize("stored", ["10-K/10-Q", None])
@pytest.mark.parametrize(
    ("cover", "url"),
    [
        ("FORM 40-F Annual report. " * 8, "https://x/d1.htm"),
        ("Indicate by check mark. " * 8, "https://x/acme40f.htm"),
    ],
)
def test_a_40f_after_old_10ks_is_read_as_one(
    store: KernelStore, stored: str | None, cover: str, url: str
) -> None:
    if stored:
        store.set_issuer_accounting(1, filing_regime=stored)
    file(store, filings.ANNUAL, "2024-12-31", [item("I", "1A", "An old risk.")])
    file(store, filings.QUARTERLY, "2025-09-30", [item("I", "2", "An old quarter.")])
    file(store, filings.ANNUAL, YEAR, [({"item": "cover"}, cover)], url)
    file(store, filings.EARNINGS, QUARTER, plain(prose("The third quarter")))
    routed = filings.route_research(store, 1)
    assert (routed.regime, routed.annual_form, routed.period_end) == ("40-F/6-K", "40-F", QUARTER)
    assert texts(routed, "quarter_mdna") == [prose("The third quarter")]
    assert "An old" not in json.dumps(routed.sections)


@pytest.mark.parametrize(
    ("forms", "regime"),
    [
        (["6-K", "40-F", "10-Q", "10-K"], "40-F/6-K"),
        (["10-Q", "6-K", "20-F"], "10-K/10-Q"),
        (["6-K", "10-Q", "10-K"], "20-F/6-K"),
        (["8-K", "10-K"], "10-K/10-Q"),
        (["8-K"], None),
    ],
)
def test_the_newest_form_sets_the_stored_regime(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch, forms: list[str], regime: str | None
) -> None:
    recent = {"form": forms, "primaryDocument": [""] * len(forms)}

    def listed(_cik: str) -> object:
        return {"filings": {"recent": recent}}

    monkeypatch.setattr(acquire, "submissions_index", listed)
    acquire.sec_reports(store, ticker="ACME", today=DAY, cik="1")
    assert store.filing_regime(1) == regime


COVER = [({"item": "cover"}, "Commission File Number. Indicate by check mark. " * 8)]
FOLDER = "https://www.sec.gov/Archives/edgar/data/1/000126001/"
AIF_BODY = (
    "<html><head><title>x</title></head><body><p>ANNUAL INFORMATION FORM</p>"
    "<p>TABLE OF CONTENTS General Development of the Business 4 Risk Factors 30</p>"
    + "".join(f"<p>{prose(f'Legal note {n}')}</p>" for n in range(4))
    + f"<p>GENERAL DEVELOPMENT OF THE BUSINESS {prose('A gold stream')}</p>" * 4
    + f"<p>RISK FACTORS {prose('The gold price')}</p>" * 4
    + "</body></html>"
)
MDNA_BODY = (
    "<html><body><p>MANAGEMENT&#8217;S DISCUSSION AND ANALYSIS</p>"
    + f"<p>{prose('Stream revenue')}</p>" * 6
    + "</body></html>"
)


def index(rows: Sequence[tuple[str, str, str]]) -> str:
    """A filing index of (description, file name, type) rows."""
    path = FOLDER.removeprefix("https://www.sec.gov")
    return "<table>" + "".join(
        f'<tr><td>{n}</td><td>{description}</td><td><a href="{path}{name}">{name}</a></td>'
        f"<td>{kind}</td><td>9</td></tr>"
        for n, (description, name, kind) in enumerate(rows, 1)
    ) + "</table>"  # fmt: skip


def serve(monkeypatch: pytest.MonkeyPatch, pages: dict[str, str]) -> list[str]:
    """SEC answers for one 40-F filer; a page not listed fails. Returns the files asked for."""
    recent = {
        "form": ["6-K", "40-F"],
        "accessionNumber": ["0001-26-002", "0001-26-001"],
        "primaryDocument": ["r.htm", "x40f.htm"],
        "reportDate": [QUARTER, YEAR],
        "filingDate": ["2026-11-05", "2026-03-20"],
        "acceptanceDateTime": ["2026-11-05T12:00:00.000Z", "2026-03-20T12:00:00.000Z"],
    }
    asked: list[str] = []

    def get(url: str) -> bytes:
        if "submissions" in url:
            return json.dumps({"fiscalYearEnd": "1231", "filings": {"recent": recent}}).encode()
        name = url.rsplit("/", 1)[1]
        asked.append(name)
        if name not in pages:
            raise requests.ConnectionError(name)
        return pages[name].encode()

    monkeypatch.setattr(acquire, "_get", get)
    return asked


PRIMARY = f"<html><body><p>{'Annual report on Form 40-F. Indicate by check mark. ' * 12}</p></body></html>"
INDEX = "0001-26-001-index.htm"


def reports(store: KernelStore) -> list[acquire.Acquired]:
    got = acquire.sec_reports(store, ticker="ACME", today=DAY, cik="1")
    for document in got:
        if document.document_id is not None:
            assert extract.document(store, document.document_id).status in {"extracted", "reused"}
    return got


def test_40f_keeps_the_aif_and_mdna_exhibits_and_routes_them(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = [
        ("FORM 40-F", "x40f.htm", "40-F"),
        ("CEO CERTIFICATION, SECTION 302", "ex1.htm", "EX-99.1"),
        ("CONSENT OF AUDITOR, ANNUAL INFORMATION FORM", "ex2.htm", "EX-99.2"),
        ("ANNUAL FINANCIAL STATEMENTS", "ex3.htm", "EX-99.3"),
        ("MANAGEMENT'S DISCUSSION AND ANALYSIS", "ex4.htm", "EX-99.4"),
        ("ANNUAL INFORMATION FORM", "ex5.pdf", "EX-99.5"),
        ("ANNUAL INFORMATION FORM", "ex5.htm", "EX-99.5"),
        ("MINING DISCLOSURE", "ex6.htm", "EX-99.6"),
    ]
    pages = {"x40f.htm": PRIMARY, INDEX: index(listed), "ex4.htm": MDNA_BODY, "ex5.htm": AIF_BODY}
    asked = serve(monkeypatch, pages)
    assert [a.status for a in reports(store)] == ["acquired"] * 3
    assert sorted(asked) == sorted(["x40f.htm", INDEX, "ex4.htm", "ex5.htm"])
    held = store.documents(issuer_id=1, kinds=[acquire.ANNUAL_EXHIBIT_KIND])
    assert {(d["period_end"], d["accession"]) for d in held} == {(YEAR, "0001-26-001")}

    file(store, filings.EARNINGS, QUARTER, plain(prose("The third quarter")))
    routed = filings.route_research(store, 1)
    assert (routed.regime, routed.annual_form, routed.period_end) == ("40-F/6-K", "40-F", QUARTER)
    assert "GENERAL DEVELOPMENT OF THE BUSINESS" in texts(routed, "business")[0]
    assert "RISK FACTORS" in texts(routed, "risk_factors")[0]
    assert "Stream revenue" in texts(routed, "annual_mdna")[0]
    assert texts(routed, "quarter_mdna") == [prose("The third quarter")] and routed.gaps == []

    asked.clear()  # a second read finds both kept and asks only for the primary document
    assert [a.status for a in reports(store)] == ["reused"] * 3 and asked == ["x40f.htm"]


def test_unnamed_40f_exhibits_are_known_by_the_title_they_open_with(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = [(f"EX-99.{n}", f"ex99-{n}.htm", f"EX-99.{n}") for n in range(1, 12)]
    consent = "<html><p>CONSENT. We consent to the use of the Annual Information Form.</p></html>"
    pages = {f"ex99-{n}.htm": consent for n in range(1, 12)}
    pages |= {"x40f.htm": PRIMARY, INDEX: index(listed)}
    pages |= {"ex99-2.htm": MDNA_BODY, "ex99-5.htm": AIF_BODY}
    asked = serve(monkeypatch, pages)
    got = reports(store)
    assert len(got) == 3 and asked[-1] == "ex99-5.htm"  # stops once both are found
    assert {"business", "risk_factors", "annual_mdna"} <= set(
        filings.route_research(store, 1).sections
    )
    pages |= {"ex99-2.htm": consent, "ex99-5.htm": consent}
    store.conn.execute("DELETE FROM coverage")
    asked.clear()
    acquire.sec_reports(store, ticker="OTHER", today=DAY, cik="1")
    assert len(asked) == 2 + acquire.EXHIBIT_LOOKS
    other = store.coverage(store.ensure_issuer("OTHER"))
    assert [r["reason_code"] for r in other] == ["no_annual_exhibits"]


STATEMENTS_BODY = (
    "<html><body><p>MANAGEMENT&#8217;S RESPONSIBILITY FOR FINANCIAL REPORTING</p>"
    "<p>The figures are consistent with the MD&amp;A and the Annual Information Form.</p>"
    + f"<p>{prose('Accounting policy')}</p>" * 6
    + "</body></html>"
)


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("small_caps", [False, True])
def test_financial_statements_are_never_kept_as_the_mdna(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch, named: bool, small_caps: bool
) -> None:
    mdna = MDNA_BODY.replace("Stream revenue", "Read with the financial statements, revenue")
    if small_caps:
        title = "<b>M</b><i>ANAGEMENT&#8217;S</i> <b>D</b><i>ISCUSSION</i>"
        mdna = mdna.replace("MANAGEMENT&#8217;S DISCUSSION", title)
    listed = [
        ("EX-99.1", "ex99-1.htm", "EX-99.1"),
        ("ANNUAL FINANCIAL STATEMENTS" if named else "EX-99.2", "ex99-2.htm", "EX-99.2"),
        ("EX-99.3", "ex99-3.htm", "EX-99.3"),
    ]
    pages = {"x40f.htm": PRIMARY, INDEX: index(listed)}
    pages |= {"ex99-1.htm": AIF_BODY, "ex99-2.htm": STATEMENTS_BODY, "ex99-3.htm": mdna}
    asked = serve(monkeypatch, pages)
    assert [a.status for a in reports(store)] == ["acquired"] * 3
    assert ("ex99-2.htm" in asked) is not named  # named as statements, it is looked at last
    held = store.documents(issuer_id=1, kinds=[acquire.ANNUAL_EXHIBIT_KIND])
    assert {d["url"].rsplit("/", 1)[1] for d in held} == {"ex99-1.htm", "ex99-3.htm"}
    routed = filings.route_research(store, 1)
    assert "Read with the financial statements" in texts(routed, "annual_mdna")[0]
    assert "Accounting policy" not in json.dumps(routed.sections) and routed.gaps == []


def test_statements_already_held_are_a_gap_and_not_the_mdna(store: KernelStore) -> None:
    store.set_issuer_accounting(1, filing_regime="40-F/6-K")
    file(store, filings.ANNUAL, YEAR, COVER)
    risks = f"RISK FACTORS {prose('The gold price')}"
    file(store, filings.EXHIBIT, YEAR, plain("ANNUAL INFORMATION FORM", risks))
    policy = f"See the MD&A. {prose('Accounting policy')}"
    file(store, filings.EXHIBIT, YEAR, plain("Consolidated Financial Statements", policy))
    routed = filings.route_research(store, 1)
    assert "annual_mdna" not in routed.sections
    assert routed.gaps == ["40-F annual mdna: section not located in the stored text"]


NOTICE = "This has forward-looking statements. The forward-looking statements may be wrong. "


def test_an_mdna_title_among_boilerplate_does_not_lose_the_mdna(store: KernelStore) -> None:
    store.set_issuer_accounting(1, filing_regime="40-F/6-K")
    file(store, filings.ANNUAL, YEAR, COVER)
    title = f"MANAGEMENT'S DISCUSSION AND ANALYSIS {NOTICE}"
    body = [prose(f"Stream revenue {n}") for n in range(4)]
    end = f"Management's Discussion and Analysis is approved. {prose('The board')}"
    file(store, filings.EXHIBIT, YEAR, plain(title, *body, end))
    assert texts(filings.route_research(store, 1), "annual_mdna") == [*body, end]


@pytest.mark.parametrize(
    "contents",
    [
        "Corporate Structure 3 Risk Factors 30 Dividends 41",
        "Corporate Structure .... 3 Risk Factors Relating to the Company .... 30 Dividends .... 41",
        "Corporate Structure Risk Factors Dividends Capital Structure Market for Securities "
        "Directors and Officers Legal Proceedings Transfer Agents Material Contracts Experts "
        "Additional Information Audit Committee Charter Glossary of Terms Mineral Projects",
    ],
)
@pytest.mark.parametrize("heading", ["RISK FACTORS", "R ISK F ACTORS", "Risk Factors"])
def test_aif_risks_are_found_when_their_heading_sits_in_boilerplate(
    store: KernelStore, contents: str, heading: str
) -> None:
    store.set_issuer_accounting(1, filing_regime="40-F/6-K")
    file(store, filings.ANNUAL, YEAR, COVER)
    opening = f"ANNUAL INFORMATION FORM {contents}"
    refers = f"{NOTICE}They are listed under the heading Risk Factors in this form. {NOTICE}"
    risks = [prose("The gold price"), prose("Title to land")]
    body = [prose("The structure"), f"{heading} {NOTICE}", *risks]
    file(store, filings.EXHIBIT, YEAR, plain(opening, refers, *body))
    routed = filings.route_research(store, 1)
    assert texts(routed, "risk_factors") == risks
    assert routed.gaps == ["40-F annual mdna: section not located in the stored text"]


@pytest.mark.parametrize("first", [filings.EARNINGS, filings.EXHIBIT])
def test_an_exhibit_also_filed_on_a_6k_is_kept_as_both(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    listed = [("ANNUAL INFORMATION FORM", "d1.htm", "EX-99.1"), ("MD&amp;A", "d2.htm", "EX-99.2")]
    pages = {"x40f.htm": PRIMARY, INDEX: index(listed), "d1.htm": AIF_BODY, "d2.htm": MDNA_BODY}
    asked = serve(monkeypatch, pages)

    def on_6k() -> str:
        return acquire.store_bytes(
            store, ticker="ACME", source="sec_edgar", kind=filings.EARNINGS, url="https://x/6k.htm",
            content=MDNA_BODY.encode(), period_end=YEAR, accession="0001-26-000",
        ).status  # fmt: skip

    if first == filings.EARNINGS:
        assert on_6k() == "acquired"
    assert [a.status for a in reports(store)] == ["acquired"] * 3
    assert on_6k() == ("reused" if first == filings.EARNINGS else "acquired")
    kinds = [str(d["kind"]) for d in store.documents(issuer_id=1)]
    assert sorted(kinds) == sorted([filings.ANNUAL, *[filings.EXHIBIT] * 2, filings.EARNINGS])
    assert "Stream revenue" in texts(filings.route_research(store, 1), "annual_mdna")[0]
    asked.clear()  # nothing is looked up again
    assert [a.status for a in reports(store)] == ["reused"] * 3 and asked == ["x40f.htm"]


def test_an_exhibit_only_the_index_names_is_still_routed(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = [
        ("ANNUAL INFORMATION FORM", "d1.htm", "EX-99.1"),
        ("MANAGEMENT'S DISCUSSION AND ANALYSIS", "d2.htm", "EX-99.2"),
    ]
    untitled = "<html><body>" + f"<p>{prose('Stream revenue')}</p>" * 6 + "</body></html>"
    pages = {"x40f.htm": PRIMARY, INDEX: index(listed), "d1.htm": AIF_BODY, "d2.htm": untitled}
    serve(monkeypatch, pages)
    reports(store)
    routed = filings.route_research(store, 1)
    assert "Stream revenue" in texts(routed, "annual_mdna")[0] and routed.gaps == []


def test_a_failed_exhibit_fetch_leaves_the_40f_and_says_so(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    pages = {"x40f.htm": PRIMARY}
    serve(monkeypatch, pages)
    got = reports(store)
    assert [(a.status, a.reason) for a in got] == [
        ("acquired", None),
        ("failed", "fetch_failed:ConnectionError"),
    ]
    status = {r["document_kind"]: r["acquisition_status"] for r in store.coverage(1)}
    assert status == {"sec_annual_report": "acquired", "sec_annual_exhibit": "failed"}
    listed = [("AIF", "ex1.htm", "EX-99.1"), ("MD&amp;A", "ex2.htm", "EX-99.2")]
    pages |= {INDEX: index(listed), "ex2.htm": MDNA_BODY}
    assert [a.status for a in reports(store)] == ["reused", "acquired", "failed"]
    pages["ex1.htm"] = AIF_BODY  # the missing one is asked for again
    assert [a.status for a in reports(store)] == ["reused", "acquired", "reused"]


@pytest.mark.parametrize("stored", ["40-F/6-K", None])
def test_40f_without_its_exhibits_falls_back_to_its_cover_and_6k(
    store: KernelStore, stored: str | None
) -> None:
    if stored:
        store.set_issuer_accounting(1, filing_regime=stored)
    body = ({"item": "cover"}, prose("A royalty portfolio"))
    file(store, filings.ANNUAL, YEAR, [*COVER, body])
    file(store, filings.EARNINGS, QUARTER, plain(prose("The third quarter")))
    routed = filings.route_research(store, 1)
    assert (routed.regime, routed.period_end) == ("40-F/6-K", QUARTER)
    assert texts(routed, "business") == [body[1]]  # the check-mark cover text is left out
    assert texts(routed, "quarter_mdna") == [prose("The third quarter")]
    assert routed.gaps == [
        "40-F annual exhibits (AIF/MD&A) not yet acquired; using 40-F cover and 6-K filings"
    ]


def test_a_bare_40f_cover_is_still_a_source(store: KernelStore) -> None:
    store.set_issuer_accounting(1, filing_regime="40-F/6-K")
    file(store, filings.ANNUAL, YEAR, COVER)
    bundle = research.evidence(store, "ACME", DAY)
    assert bundle["sections"] and bundle["source_gaps"]


def test_an_mdna_exhibit_leads_the_newest_6k(store: KernelStore) -> None:
    store.set_issuer_accounting(1, filing_regime="40-F/6-K")
    file(store, filings.EARNINGS, QUARTER, plain(prose("The release")), "https://x/ex991.htm")
    file(store, filings.EARNINGS, QUARTER, plain(prose("The analysis")), "https://x/q3-mda.htm")
    routed = filings.route_research(store, 1)
    assert texts(routed, "quarter_mdna") == [prose("The analysis"), prose("The release")]
    assert len(routed.sources) == 2 and routed.gaps == ["no annual report stored"]


def test_an_issuer_outside_sec_reads_its_release_and_slides(store: KernelStore) -> None:
    file(store, filings.RELEASE, "2026-06-30", plain(prose("The June half")))
    file(store, filings.RELEASE, QUARTER, plain(prose("The September quarter")))
    file(store, filings.DECK, "2026-06-30", plain("Our business", "Widgets for hospitals"))
    routed = filings.route_research(store, 1)
    assert (routed.regime, routed.annual_form, routed.period_end) == ("ir_only", None, QUARTER)
    assert texts(routed, "quarter_mdna") == [prose("The September quarter")]
    assert texts(routed, "business") == ["Our business", "Widgets for hospitals"]
    assert routed.gaps == ["non-SEC issuer; using IR release/presentation passages"]
    assert research.evidence(store, "ACME", DAY)["source_gaps"] == routed.gaps


def test_an_issuer_with_nothing_on_file_has_no_source(store: KernelStore) -> None:
    routed = filings.route_research(store, 1)
    assert (routed.sources, routed.sections, routed.period_end) == ([], {}, None)

    def writer(_prompt: str, _ticker: str) -> str:
        raise AssertionError("no call without a source")

    assert research.write(store, "ACME", writer, today=DAY, model=None).status == "no_source"


@pytest.mark.parametrize(
    ("url", "regime"),
    [
        ("https://x/acme-20251231x20f.htm", "20-F/6-K"),
        ("https://x/form40-f.htm", "40-F/6-K"),
        ("https://x/20f/acme10k.htm", "10-K/10-Q"),  # the folder is not the form
    ],
)
def test_a_file_name_tells_the_form_when_no_item_does(
    store: KernelStore, url: str, regime: str
) -> None:
    file(store, filings.ANNUAL, YEAR, [item("I", "1", "An opening item.")], url)
    docs = store.documents(issuer_id=1)
    assert filings.regime_for(store, 1, docs) == regime


def test_the_brief_is_given_the_case_verdict_the_gate_asks_for(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    file(store, filings.ANNUAL, YEAR, [item("I", "1", "ACME sells widgets.")])
    assert "thesis_checks" not in research.evidence(store, "ACME", DAY)
    rule = thesis.Rule("r", "Revenue growth", "lt", 10.0, "percent", 1, "")
    owner = thesis.Thesis("ACME", "sha", {}, {"r": rule})

    def get(*_: object) -> thesis.Thesis:
        return owner

    monkeypatch.setattr(thesis, "get", get)
    verdicts = [
        thesis.Verdict("r", "watch", "near", YEAR, "FY", None, "percent", "fact"),
        thesis.Verdict(
            thesis.CASE, "pressured", f"pressured: r; {thesis.UNPORTED_NOTE}: soft_1",
            YEAR, None, None, None, "rollup",
        ),
    ]  # fmt: skip
    thesis.record(store, 1, verdicts, "sha", owner.rules)
    (case,) = research.evidence(store, "ACME", DAY)["thesis_checks"]
    assert (case["cite"], case["case"]) == ("[t:case]", "pressured") and "note" in case

    def writer(asked: str, _ticker: str) -> str:
        assert '"[t:case]"' in asked
        return (
            "## The case in brief\nACME sells widgets [p:1]. The case is pressured [t:case]; "
            "the remaining qualitative rules were not judged.\n"
        )

    memo = research.write(store, "ACME", writer, today=DAY, model=None)
    assert memo.status == "saved", memo.failures
    skill = loop.skill("research")
    assert "- `thesis_checks`" in skill and "`[t:case]`" in skill


@pytest.mark.parametrize(
    ("engine", "name"),
    [
        ("fcff", "FCFF"),
        ("excess_return", "excess-return"),
        ("bank_excess_return", "excess-return"),
        ("reit_affo", "AFFO"),
        ("meli_sotp", "sum-of-the-parts"),
        ("driver:acv", "ACV driver"),
        ("driver:capacity_capex", "capacity driver"),
        ("driver:wafer", "wafer driver"),
        ("driver:take_rate", "take-rate driver"),
        ("driver:custom_unit", "custom unit driver"),
        ("legacy_value", "legacy value"),
    ],
)
def test_dcf_engines_are_named_in_prose(engine: str, name: str) -> None:
    assert valuation.engine_name(engine) == name


def test_code_written_sections_carry_no_internal_words(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not any("_" in valuation.engine_name(engine) for engine in dcf.ENGINES)
    assert not any(":" in valuation.engine_name(engine) for engine in dcf.ENGINES)

    def row(key: str, value: float, kind: str, detail: dict[str, Any] | None = None) -> None:
        store.add_series(
            [
                {
                    "series_key": key, "ticker": "ACME", "kind": kind, "observed_on": "2026-12-23",
                    "value": value, "unit": "USD", "currency": "USD", "publisher": "test",
                    "detail_json": json.dumps(detail) if detail else None,
                    "captured_at": "2026-12-23T00:00:00+00:00", "supersedes_id": None,
                }
            ]
        )  # fmt: skip

    row("price:ACME", 100.0, "price")
    row("dcf:ACME:meli_sotp", 120.0, "dcf", {"engine": "meli_sotp"})
    text = valuation.line(store, "ACME", DAY)
    assert "The latest DCF (sum-of-the-parts, " in text and "meli_sotp" not in text
    assert "multiples are derived from reported figures and consensus" in text
    assert "kernel calculations" not in text

    cells: dict[str, tuple[float, str, str]] = {
        YEAR: (10.0, "[f:1]", "percent"),
        QUARTER: (12.0, "[f:2]", "percent"),
    }

    def rows(*_: object) -> list[drivers.Row]:
        return [drivers.Row("Growth", dict(cells))]

    def passes(*_: object, **__: object) -> tuple[list[Any], list[Any]]:
        return [], []

    monkeypatch.setattr(drivers, "_rows", rows)
    monkeypatch.setattr(drivers.artifacts, "check", passes)
    table = drivers.section(store, "ACME", [YEAR, QUARTER])
    assert "Reported and derived figures; n/a means unavailable, not zero." in table
    assert "no stored value" not in table and "Built by code" not in table


# A new registrant: no annual report, an IPO prospectus and one 10-Q.
CONTENTS = "RISK FACTORS ........ 28 MANAGEMENT\N{RIGHT SINGLE QUOTATION MARK}S DISCUSSION AND ANALYSIS OF FINANCIAL CONDITION AND RESULTS OF OPERATIONS ........ 74 BUSINESS ........ 131"
PROSPECTUS_TEXT = (
    CONTENTS,
    "See “RISK FACTORS” and the section “Business” before you invest.",
    f"27 Table of Contents RISK FACTORS {prose('The power supply')}",
    f"74 Table of Contents MANAGEMENT\N{RIGHT SINGLE QUOTATION MARK}S DISCUSSION AND ANALYSIS OF FINANCIAL CONDITION AND RESULTS OF OPERATIONS {prose('Compute revenue')}",
    f"130 Table of Contents BUSINESS {prose('The rocket')}",
)


def test_a_prospectus_stands_in_until_the_first_annual_report(store: KernelStore) -> None:
    file(store, filings.PROSPECTUS, "2026-03-31", plain(*PROSPECTUS_TEXT))
    file(store, filings.QUARTERLY, QUARTER, [item("I", "2", "The quarter grew.")])
    routed = filings.route_research(store, 1)
    assert (routed.regime, routed.annual_form, routed.period_end) == ("10-K/10-Q", None, QUARTER)
    assert texts(routed, "risk_factors") == list(PROSPECTUS_TEXT[2:])
    assert texts(routed, "annual_mdna") == list(PROSPECTUS_TEXT[3:])
    assert texts(routed, "business") == [PROSPECTUS_TEXT[4]]
    assert texts(routed, "quarter_mdna") == ["The quarter grew."]
    assert routed.gaps == ["no annual report stored; the IPO prospectus stands in for it"]

    file(store, filings.ANNUAL, "2026-12-31", [item("I", "1", "We launch rockets.")])
    routed = filings.route_research(store, 1)
    assert texts(routed, "business") == ["We launch rockets."]
    assert [s["kind"] for s in routed.sources] == [filings.ANNUAL]


def test_a_prospectus_section_is_found_by_its_page_and_not_its_capitals(store: KernelStore) -> None:
    pages = (
        "Risk Factors 28 Business 131",
        "12 Table of Contents Risk Factors Summary Our growth may slow.",
        "within 10 Business Days of closing. 14 Table of Contents Business Combinations We buy firms.",
        "31 Table of Contents Risk Factors Investing in our stock involves risk.",
        "131 Table of Contents Business Overview We launch rockets.",
    )
    file(store, filings.PROSPECTUS, "2026-03-31", plain(*pages))
    routed = filings.route_research(store, 1)
    assert texts(routed, "risk_factors") == list(pages[3:])
    assert texts(routed, "business") == [pages[4]]


def test_a_prospectus_section_with_no_title_is_a_stated_gap(store: KernelStore) -> None:
    file(store, filings.PROSPECTUS, "2026-03-31", plain(*PROSPECTUS_TEXT[:3]))
    routed = filings.route_research(store, 1)
    assert set(routed.sections) == {"risk_factors"}
    assert "prospectus business: section not located" in routed.gaps
    assert "prospectus annual mdna: section not located" in routed.gaps


@pytest.mark.parametrize(
    ("forms", "days_ago", "found"),
    [
        (["10-Q", "424B4", "S-1/A", "S-1"], 200, 1),  # listed: the final prospectus
        (["6-K", "424B4", "F-1"], 200, 1),  # a foreign issuer
        (["S-1/A", "S-1/A", "S-1"], 200, 0),  # not priced yet: the newest draft
        (["10-Q", "10-K", "424B4", "S-1"], 200, None),  # the first annual report ends the exception
        (["10-K/A", "424B4", "S-1"], 200, None),
        (["10-Q", "424B4", "424B2"], 200, None),  # an old issuer selling new securities
        (["10-Q", "424B4", "S-1"], 500, None),  # an old listing whose annual report is missing
        ([], 0, None),
    ],
)
def test_the_recent_ipo_rule(forms: list[str], days_ago: int, found: int | None) -> None:
    today = dt.date(2026, 12, 27)
    filed = [(today - dt.timedelta(days=days_ago)).isoformat()] * len(forms)
    assert filings.recent_ipo(forms, filed, today) == found


@pytest.mark.parametrize(
    ("forms", "wanted"),
    [
        (["10-Q", "424B4", "S-1/A", "S-1"], ["d0.htm", "d1.htm"]),
        (["10-Q", "10-K", "424B4", "S-1"], ["d0.htm", "d1.htm"]),  # an annual report exists
    ],
)
def test_sec_reports_takes_the_prospectus_only_without_an_annual_report(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch, forms: list[str], wanted: list[str]
) -> None:
    count = len(forms)
    recent = {
        "form": forms,
        "accessionNumber": [f"0001-26-00{n}" for n in range(count)],
        "primaryDocument": [f"d{n}.htm" for n in range(count)],
        "reportDate": [QUARTER if form.startswith("10-") else "" for form in forms],
        "filingDate": ["2026-10-22"] * count,
        "acceptanceDateTime": ["2026-10-22T12:00:00.000Z"] * count,
    }
    asked: list[str] = []

    def get(url: str) -> bytes:
        if "submissions" in url:
            return json.dumps({"fiscalYearEnd": "1231", "filings": {"recent": recent}}).encode()
        asked.append(url.rsplit("/", 1)[1])
        return f"<html><body><p>{url}</p></body></html>".encode()

    monkeypatch.setattr(acquire, "_get", get)
    assert [a.status for a in acquire.sec_reports(store, ticker="ACME", today=DAY, cik="1")] == [
        "acquired"
    ] * len(wanted)
    assert sorted(asked) == wanted
    held = store.documents(issuer_id=1, kinds=[filings.PROSPECTUS])
    assert len(held) == (0 if "10-K" in forms else 1)


def announced(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch, rows: Sequence[tuple[str, ...]]
) -> list[acquire.Acquired]:
    """What ``sec_reports`` keeps, extracted, for (form, filed, report date, items, text) rows."""
    names = [f"0001-26-{n:03}" for n in range(len(rows))]
    recent = {
        "form": [r[0] for r in rows],
        "accessionNumber": names,
        "primaryDocument": [f"d{n}.htm" for n in range(len(rows))],
        "filingDate": [r[1] for r in rows],
        "reportDate": [r[2] for r in rows],
        "items": [r[3] for r in rows],
        "acceptanceDateTime": [f"{r[1]}T21:00:00.000Z" for r in rows],
    }

    def get(url: str) -> bytes:
        if "submissions" in url:
            return json.dumps({"fiscalYearEnd": "1231", "filings": {"recent": recent}}).encode()
        name = url.rsplit("/", 1)[1]
        if name.endswith("-index.htm"):
            n = names.index(name.removesuffix("-index.htm"))
            listed = [("MAIN", f"d{n}.htm", rows[n][0])]
            listed += [("PRESS RELEASE", f"x{n}.htm", "EX-99.1")] if rows[n][0] == "8-K" else []
            return index(listed).encode()
        text = rows[int(name[1:-4])][4] if name[0] == "d" else f"Exhibit to {name}."
        return f"<html><body><p>{text}</p></body></html>".encode()

    monkeypatch.setattr(acquire, "_get", get)
    return reports(store)


TEN_K = "PART I Item 1. Business " + prose("Widgets")
TALKS = "FORM 8-K cover. " * 120 + "Item 1.02 The merger talks with Beta ended."


def test_announcements_after_the_quarter_go_from_sec_to_the_memo(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    announced(store, monkeypatch, [
        ("8-K", "2026-12-09", "2026-12-07", "1.02,9.01", TALKS),
        ("8-K", "2026-12-02", "", "5.02", "Item 5.02 The CFO left."),
        ("8-K", "2026-11-20", "2026-11-19", "5.07", "Item 5.07 Votes."),
        ("8-K", "2026-10-29", "2026-10-29", "2.02,8.01", "Item 2.02 Results."),
        ("10-Q", "2026-10-30", QUARTER, "", "Item 2. Management's Discussion " + prose("Sales")),
        ("8-K", "2026-08-04", "2026-08-03", "8.01", "Item 8.01 Before the quarter ended."),
        ("10-K", "2026-02-20", YEAR, "", TEN_K),
    ])  # fmt: skip
    held = store.documents(issuer_id=1, kinds=[filings.OTHER_FILING])
    assert {(d["period_end"], d["filed_at"], d["accession"]) for d in held} == {
        ("2026-12-07", "2026-12-09T21:00:00+00:00", "0001-26-000"),  # the event, not the quarter
        ("2026-12-02", "2026-12-02T21:00:00+00:00", "0001-26-001"),  # no report date: as filed
    }
    later = research.evidence(store, "ACME", DAY)["later_announcements"]
    assert [row["event_date"] for row in later] == ["2026-12-07"] * 2 + ["2026-12-02"] * 2
    assert "talks with Beta ended" in later[0]["text"]  # past the cover, before the exhibit
    assert later[1]["text"].startswith("Exhibit") and later[2]["text"] == "Item 5.02 The CFO left."
    assert all(set(row) == {"cite", "event_date", "text"} for row in later)
    assert filings.later_announcements(store, 1, QUARTER, "2026-12-06") == later[2:]
    assert filings.later_announcements(store, 1, "2026-12-07", DAY.isoformat()) == []


def test_a_6k_that_reports_no_quarter_is_dated_by_its_event(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = "Acme Reports Q3 2026 Results</p><table><tr><td></td><td>Three months ended "
    results += "September 30,</td></tr><tr><td></td><td>2026</td><td>2025</td></tr><tr><td>Revenue"
    results += "</td><td>$ 450.1</td><td>$ 275.7</td></tr></table><p>"
    announced(store, monkeypatch, [
        ("6-K", "2026-12-10", "2026-12-08", "", "Acme signed a lease."),
        ("6-K", "2026-12-01", "2026-12-01", "", "Acme bought back shares."),
        ("6-K", "2026-11-12", "2026-11-12", "", results),
        ("6-K", "2026-11-05", QUARTER, "", "Dated to its quarter: the earnings step reads it."),
        ("20-F", "2026-03-20", YEAR, "", TEN_K),
    ])  # fmt: skip
    kept = {
        (d["kind"], d["period_end"])
        for d in store.documents(issuer_id=1, kinds=[filings.OTHER_FILING, filings.EARNINGS])
    }
    assert kept == {
        (filings.OTHER_FILING, "2026-12-08"),
        (filings.OTHER_FILING, "2026-12-01"),
        (filings.EARNINGS, QUARTER),
    }
    acquire.sec_filings(store, ticker="ACME", since=QUARTER, cik="1")
    notice = store.document_by_accession("0001-26-003")  # it holds no results: its filing day
    assert notice is not None and notice["period_end"] == "2026-11-05"


def test_at_most_six_announcements_of_four_passages_each_are_read(store: KernelStore) -> None:
    for day in range(1, 9):
        file(
            store, filings.OTHER_FILING, f"2026-12-0{day}", plain(*(f"Text {n}." for n in range(6)))
        )
    file(store, filings.OTHER_FILING, "2026-12-09", [])  # an ownership form: no text
    later = filings.later_announcements(store, 1, QUARTER, DAY.isoformat())
    days = [f"2026-12-0{day}" for day in range(8, 2, -1)]
    assert [row["event_date"] for row in later] == [day for day in days for _ in range(4)]


def test_a_source_with_no_period_end_does_not_stop_the_memo(store: KernelStore) -> None:
    file(store, filings.ANNUAL, None, [item("I", "1", "We sell widgets.")])
    file(store, filings.OTHER_FILING, "2026-12-07", plain("Item 8.01 The talks ended."))
    assert "later_announcements" not in research.evidence(store, "ACME", DAY)  # no quarter end

    def writer(asked: str, ticker: str) -> str:
        return "## The case in brief\n\nThe company sells widgets."

    memo = research.write(store, "ACME", writer, today=DAY, model=None)
    assert (memo.status, memo.period_end) == ("saved", DAY.isoformat())
    file(store, filings.QUARTERLY, QUARTER, [item("I", "2", "Sales rose.")])
    (row,) = research.evidence(store, "ACME", DAY)["later_announcements"]
    assert (row["event_date"], row["text"]) == ("2026-12-07", "Item 8.01 The talks ended.")
