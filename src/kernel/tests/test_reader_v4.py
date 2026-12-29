"""Option B v4 reader: Home, the company hub, report spine and side panel, Explorer, Library,
Trust, Risk and Triage. Synthetic data only. The rules here are the owner's: no coloured left rule, no white folded card, no
absent figure shown as zero, no stored token in the reading text."""

from __future__ import annotations

import datetime as dt
import html
import importlib
import json
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import (
    commitments,
    dcf,
    guards,
    llm,
    loop,
    reader,
    reader_style,
    reader_v4,
    review,
    risk,
    risk_view,
    segments,
    thesis,
)
from kernel.store import KernelStore
from kernel.tests.conftest import serve_http
from kernel.tests.dcf_synthetic import FCFF

NOW = dt.datetime.now(dt.UTC)
ENDS = ("2025-09-30", "2025-12-31", "2026-03-31", "2026-06-30", "2026-09-30")
BRIEF = """# Acme earns more from each seat

## The case in brief

Revenue was **$1.2 billion** [f:5][p:1] and the case holds [t:growth].

## How it makes money

Acme sells seats [p:1].

### Revenue segments and billing

- Alpha is the larger part [f:20].

### Moat and switching-cost test

Unverified hypothesis: customers stay.

## What to watch

| Metric | Now |
|---|---|
| Revenue | $1.2 billion [f:5] |
"""


def _stamp(days: float) -> str:
    return (NOW - dt.timedelta(days=days)).isoformat(timespec="seconds")


def _fact(
    ident: int, issuer: int, key: str, end: str, value: float | None, **more: Any
) -> dict[str, Any]:
    quarter = {"03": "Q1", "06": "Q2", "09": "Q3", "12": "Q4"}[end[5:7]]
    row: dict[str, Any] = {
        "id": ident, "issuer_id": issuer, "metric_key": key, "period_end": end, "value": value,
        "period_type": quarter, "unit": "USD", "currency": "USD", "kind": "reported",
        "status": "admitted", "basis": "GAAP", "dims_json": None, "text_value": None,
        "document_id": 1, "passage_id": 1, "raw_value_text": None, "excerpt": None,
        "extractor": None, "captured_at": None,
    }  # fmt: skip
    return row | more


def _guided(ident: int, metric: str, target: str, low: float, **more: Any) -> dict[str, Any]:
    """A guidance fact as ``commitments._row`` stores it, made in the quarter to 2026-09-30."""
    given: dict[str, Any] = {
        "comparator": "ge",
        "high": None,
        "span": "quarter",
        "unit": "USD",
    } | more
    bounds = {k: given[k] for k in ("comparator", "high", "span")} | {"low": low, "formula": None}
    return _fact(
        ident, 1, commitments.CLAIM + metric, target, low, kind="management_claim", unit=given["unit"],
        currency=None, period_type=None, basis=None, document_id=2, passage_id=2,
        dims_json=json.dumps({"made": "2026-09-30", "span": given["span"]}),
        text_value=json.dumps(bounds, sort_keys=True), excerpt="We expect it.",
    )  # fmt: skip


def _run(job: str, status: str, days: float, **detail: Any) -> dict[str, Any]:
    return {
        "job": job, "started_at": _stamp(days), "status": status, "detail_json": json.dumps(detail),
    }  # fmt: skip


def seed(path: Path, root: Path) -> None:
    """ACME held with everything on file, BETA evaluated with little, WCH only watched."""
    root.mkdir(parents=True, exist_ok=True)
    rule = {"rule_id": "growth", "kpi_name": "growth", "comparator": "lt", "threshold": 10.0,
            "unit": "percent", "narrative": "Revenue growth stays above 10%"}  # fmt: skip
    document = {"ticker": "ACME", "name": "Acme <Works>", "break_rules": [rule]}
    (root / "ACME.json").write_text(json.dumps(document), encoding="utf-8")
    store = KernelStore.create(path)
    store.begin()
    store.insert_rows(
        "issuers",
        [
            {"id": 1, "ticker": "ACME", "list_type": "portfolio"},
            {"id": 2, "ticker": "BETA", "list_type": None},
            {"id": 3, "ticker": "WCH", "list_type": None},
            {"id": 4, "ticker": "PEER", "list_type": "peer"},
        ],
    )
    store.add_to_list("evaluation", "BETA", added_at="2026-11-01", note="Cheap on cash flow")
    store.add_to_list("watchlist", "WCH", added_at="2026-11-01", note="Gross margin <ramp>")
    store.insert_rows(
        "documents",
        [
            {"id": 1, "issuer_id": 1, "kind": "sec_quarterly_report", "period_end": "2026-09-30"},
            {"id": 2, "issuer_id": 1, "kind": "ir_transcript", "period_end": "2026-09-30"},
            {"id": 3, "issuer_id": 4, "kind": "ir_transcript", "period_end": "2026-09-30"},
            {"id": 4, "issuer_id": 1, "kind": "sec_insider_filing", "period_end": "2026-09-30"},
        ],
    )
    spoken = "We expect gross margin <of> 61% next year, and the ramp continues."
    store.insert_rows(
        "passages",
        [
            {"id": 1, "document_id": 1, "kind": "page_text", "locator_json": '{"page": 2}',
             "speaker": None, "text": "Revenue <b>rose</b>. Subscription gross margin was 60%."},
            {"id": 2, "document_id": 2, "kind": "turn", "locator_json": "{}",
             "speaker": "CFO", "text": spoken},
            {"id": 3, "document_id": 3, "kind": "turn", "locator_json": "{}",
             "speaker": "CEO", "text": "A peer's gross margin fell."},
        ],
    )  # fmt: skip
    store.index_passages()
    store.insert_rows(
        "metrics",
        [
            {"key": "fin:revenue", "family": "financial", "label": "revenue", "issuer_id": None},
            {"key": "calc:gross_margin", "family": "financial", "label": "gross_margin",
             "issuer_id": None},
            {"key": "claim:fin:revenue", "family": "kpi", "label": "guidance: fin:revenue",
             "issuer_id": None},
            {"key": "kpi:ACME:seats", "family": "kpi", "label": "Paid seats", "issuer_id": 1},
            {"key": "kpi:ACME:nrr", "family": "kpi", "label": "Net retention", "issuer_id": 1},
            {"key": segments.REVENUE, "family": "financial", "label": "segment revenue",
             "issuer_id": None},
            {"key": segments.BREAK, "family": "financial", "label": "segment break",
             "issuer_id": None},
        ],
    )  # fmt: skip
    changed = json.dumps({"kind": "rename", "before": ["Beta"], "after": ["Gamma"]})
    alpha, axis = (
        '{"segment": "Alpha"}',
        json.dumps({"axis": "segment", "metric": segments.REVENUE}),
    )
    store.insert_rows(
        "facts",
        [
            *(_fact(i, 1, "fin:revenue", e, (0.8 + i / 12.5) * 1e9) for i, e in enumerate(ENDS, 1)),
            _fact(10, 1, "calc:gross_margin", ENDS[-1], 60.0, unit="percent", kind="derived"),
            _fact(11, 1, "kpi:ACME:seats", ENDS[-1], 4.2e6, unit="count", currency=None),
            _fact(20, 1, segments.REVENUE, ENDS[-1], 7e8, dims_json=alpha),
            _fact(21, 1, segments.BREAK, ENDS[-1], None, text_value=changed,
                  dims_json=axis, kind="derived"),
            _guided(30, "fin:revenue", "2026-12-31", 1.3e9),
            _fact(31, 1, "kpi:ACME:nrr", ENDS[-1], 121.0, kind="management_claim", unit="percent",
                  currency=None, raw_value_text="over 121%"),  # as ``call_kpis`` stores a bound
        ],
    )  # fmt: skip
    store.insert_rows(
        "artifacts",
        [
            {"id": n, "issuer_id": issuer, "kind": kind, "period_end": end, "body_md": body,
             "citations_json": "{}", "input_sha256": str(n), "verification": "gate-v11",
             "created_at": "2026-11-01T00:00:00+00:00"}
            for n, issuer, kind, end, body in (
                (1, 1, "research_memo", "2026-09-30", BRIEF),
                (2, 1, "post_earnings_readout", "2026-06-30", "## Quarter\n\nOld.\n"),
                (3, 1, "post_earnings_readout", "2026-09-30", "## Quarter\n\nNew.\n"),
                (4, 1, "pre_earnings_brief", "2026-12-31", "## Quarter\n\nNext.\n"),
                (5, None, "red_team", "2026-09-30", "No heading here.\n"),
            )
        ],
    )  # fmt: skip
    store.insert_rows(
        "thesis_checks",
        [
            {"issuer_id": 1, "checked_at": "2026-11-01", "line_key": key, "status": status,
             "period_end": "2026-09-30", "citations_json": '{"quarters": []}'}
            for key, status in (("growth", "met"), ("case", "intact"))
        ],
    )  # fmt: skip
    store.insert_rows(
        "runs",
        [
            _run("earnings_loop", "failed", 0.2, readouts=[{"reason": "LLMError: quota"}]),
            _run("earnings_loop", "partial", 0.4),
            _run("earnings_loop", "ok", 0.6),
            _run("deck_notes", "failed", 1, reason="quota"),
            _run("readout", "refused", 1, ticker="BETA", period_end="2026-09-30",
                 failures=[{"reason": "uncited_figure", "figure": "$1"}]),
            _run("llm_call", "failed", 2),
            _run("roster", "ok", 0.2),
            _run("tone", "ok", 30),
        ],
    )  # fmt: skip
    store.commit()
    dcf.save(store, "ACME", "fcff", FCFF, on="2026-11-01", source={})
    store.commit()
    store.close()


@pytest.fixture
def db(tmp_path: Path) -> Path:
    seed(tmp_path / "k.db", tmp_path / "holdings")
    return tmp_path / "k.db"


@pytest.fixture
def base(db: Path, tmp_path: Path) -> Iterator[str]:
    root = tmp_path / "holdings"
    with serve_http(lambda port: reader.make_handler(db, root, "2026-09-30", port)) as url:
        yield url


@pytest.fixture
def store(db: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.open(db)
    yield kernel
    kernel.close()


def _get(url: str) -> str:
    with urllib.request.urlopen(url) as response:
        return response.read().decode(errors="replace")  # a workbook link is followed too


def _content(page: str) -> str:
    """The page between the topbar and the side panel, as the reader sees it."""
    return page[page.index("<div class='view'") : page.index("<aside class='side-panel'")]


def _words(markup: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", markup)).split())


def _section(page: str, title: str) -> str:
    """From one directory heading to the next."""
    return page.split(f"<h2>{title}", 1)[1].split("<div class='sec-head'>", 1)[0]


PAGES = ("/", "/p", "/risk", "/library", "/explorer", "/explorer?q=gross+margin", "/trust",
         "/c/ACME", "/c/BETA", "/c/WCH", "/r/1", "/a", "/review", "/triage", "/triage?t=ACME",
         "/s/f1", "/s/p1", "/dcf/assumptions")  # fmt: skip


# --- shell -----------------------------------------------------------------------------------


def test_every_page_has_one_shell_a_closed_panel_and_a_theme_choice(base: str) -> None:
    for path in PAGES:
        page = _get(base + path)
        rail = page[page.index("<aside class='rail'>") : page.index("<div class='main'>")]
        assert re.findall(r"href='([^']*)'", rail) == [
            "/", "/", "/risk", "/library", "/explorer", "/trust",
        ]  # fmt: skip
        assert rail.count("class='rail-tog'") == 1
        assert page.count("id='side-panel'") == 1, path
        assert re.search(r"<aside class='side-panel'[^>]* hidden></aside>", page), path
        assert "class='k-btn k-btn-quiet k-btn-sm theme'" in page
        assert "<option value='ACME'" in page and "<option value='WCH'" in page
        assert "<option value='PEER'" not in page  # not on a list of the owner
    assert "localStorage.getItem('counterread-theme')" in _get(base + "/static/theme.js")
    assert "localStorage.setItem('counterread-theme'" in _get(base + "/static/app.js")
    current = {"/": "/", "/risk": "/risk", "/library": "/library", "/explorer": "/explorer",
               "/trust": "/trust"}  # fmt: skip
    for path, marked in current.items():
        found = re.findall(r"href='([^']*)' aria-current='page'", _get(base + path))
        assert found == [marked]
    for path in ("/p", "/a", "/review"):  # off the rail, and still served
        assert "aria-current='page'" not in _get(base + path)


def test_a_missing_page_and_a_posted_page_keep_the_company_picker(base: str, db: Path) -> None:
    kernel = KernelStore.open(db)
    kernel.begin()
    kernel.insert_rows(
        "decisions",
        [{"issuer_id": 1, "decided_on": "2026-11-01", "action": "buy", "status": "needs_why",
          "created_at": "2026-11-01"}],
    )  # fmt: skip
    kernel.commit()
    kernel.close()

    def shell(page: str) -> None:
        assert "<select class='jump'" in page and "<option value='ACME'" in page
        assert "<!--company-->" not in page
        assert "Triage <span class='k-pill k-pill-warn'>1</span>" in page

    for path, form, code in (
        ("/c/NONE", None, 404),
        ("/r/999", None, 404),
        ("/a", b"ticker=ACME&question=", 400),
    ):
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(
                urllib.request.Request(base + path, data=form, headers={"Origin": base})
            )
        assert refused.value.code == code
        shell(refused.value.read().decode())
    preview = urllib.request.Request(
        base + "/dcf/ACME", data=b"action=preview", headers={"Origin": base}
    )
    with urllib.request.urlopen(preview) as response:
        shell(response.read().decode())


def test_no_coloured_left_rule_and_no_white_folded_card(base: str) -> None:
    neutral = re.compile(r"(0|1px solid var\(--(border|hairline)\))$")
    for path in PAGES:
        page = _get(base + path)
        for value in re.findall(r"border-(?:left|inline-start)\s*:\s*([^;}]+)", page):
            assert neutral.match(value.strip()), (path, value)
        content = _content(page)
        for details in re.finditer(r"<details([^>]*)>", content):
            before = content[: details.start()]
            pinned = re.search(
                r"<div class='qdrawer qdrawer-pin'><span class='role-tag'>[^<]+</span>$", before
            )
            assert "qdrawer" in details[1] or pinned, (path, details[0])
        roles = set(re.findall(r"<span class='role-tag'>([^<]+)</span>", content))
        assert roles <= {
            "Methodology", "Supporting data", "Diagnostics", "Technical details", "Coverage note",
        }  # fmt: skip
        assert content.count("<details") == content.count("class='role-tag'"), path
    drawer = re.search(r"\.qdrawer \{([^}]*)\}", reader_style.shell_css())
    assert drawer and "background: var(--drawer-bg)" in drawer[1] and "border:" not in drawer[1]
    for palette in (reader_style.PALETTE_LIGHT, reader_style.PALETTE_DARK):
        assert palette["drawer-bg"] not in {palette["surface"], "#ffffff"}


def _luminance(colour: str) -> float:
    parts = [int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = (c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in parts)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def test_text_colours_meet_the_contrast_floor_in_both_themes() -> None:
    pairs = [
        (ink, ground)
        for ink in ("fg", "fg-soft", "muted", "link", "accent", "ok", "warn", "bad")
        for ground in ("bg", "surface", "paper", "drawer-bg")
    ]
    pairs += [
        ("fg", "accent-soft"),
        ("fg-soft", "accent-soft"),
        ("muted", "accent-soft"),
        ("link", "accent-soft"),
        ("sidebar-fg", "sidebar-on"),
    ]
    pairs += [("accent", "accent-soft"), ("accent-contrast", "accent"), ("info", "info-soft"),
              ("kpi", "kpi-soft"), ("third", "third-soft"), ("fg", "find"),
              ("sidebar-fg", "sidebar-bg"), ("sidebar-ink", "sidebar-on")]  # fmt: skip
    light, dark = reader_style.PALETTE_LIGHT, reader_style.PALETTE_DARK
    assert (light["bg"], light["surface"], light["accent"]) == ("#eef2f6", "#ffffff", "#0c665f")
    assert (dark["bg"], dark["surface"], dark["accent"]) == ("#0b1220", "#131c2b", "#63d2c6")
    for palette in (light, dark):
        for ink, ground in pairs:
            high, low = sorted(
                (_luminance(palette[ink]), _luminance(palette[ground])), reverse=True
            )
            assert (high + 0.05) / (low + 0.05) >= 4.5, (ink, ground, palette["bg"])


def test_every_reader_link_opens_and_every_page_anchor_exists(base: str) -> None:
    seen: set[str] = set()
    for path in PAGES:
        page = _get(base + path)
        ids = set(re.findall(r"\sid='([^']+)'", page))
        for raw in re.findall(r"<a[^>]*\shref='([^']+)'", page):
            href = html.unescape(raw)
            if href.startswith("#"):
                assert href[1:] in ids, (path, href)
            elif href.startswith("/"):
                seen.add(href)
    for href in sorted(seen):
        target, _, anchor = href.partition("#")
        try:
            page = _get(base + target)
        except urllib.error.HTTPError as error:
            raise AssertionError(f"{href} answers {error.code}") from error
        assert not anchor or f"id='{anchor}'" in page, href


# --- reports ---------------------------------------------------------------------------------


def test_a_report_has_a_nested_spine_an_audit_and_the_narrow_rail(base: str) -> None:
    page = _get(base + "/r/1")
    shell = page[page.index("<div class='report-shell'>") :]
    spine = shell[: shell.index("</aside>")]
    assert re.findall(r"<a class='spine-item' href='#([^']+)'", spine) == [
        "the-case-in-brief", "how-it-makes-money", "what-to-watch",
    ]  # fmt: skip
    nested = re.search(r"href='#how-it-makes-money'.*?<div class='spine-sub'>(.*?)</div>", spine)
    assert nested and re.findall(r"href='#([^']+)'", nested[1]) == [
        "revenue-segments-and-billing", "moat-and-switching-cost-test",
    ]  # fmt: skip
    assert (
        "<h2 id='how-it-makes-money'>" in shell
        and "<h3 id='moat-and-switching-cost-test'>" in shell
    )
    audit = _words(spine[spine.index("<div class='spine-audit'>") :])
    assert audit == "Edition Audit Verification gate-v11 Segment breaks 1 · Sep 2026 Basis GAAP"
    rail = shell[shell.index("<aside class='spine-rail'") :]
    assert re.findall(r"class='rail-tick' href='#([^']+)'", rail) == [
        "the-case-in-brief", "how-it-makes-money", "what-to-watch",
    ]  # fmt: skip
    assert "<h1 class='rep-h1'>Acme earns more from each seat</h1>" in shell
    css, script = _get(base + "/static/app.css"), _get(base + "/static/app.js")
    assert "--spine-width: 238px" in css and "--spine-rail-width: 56px" in css
    assert "--panel-width: 410px" in css
    opened = re.search(r"\.report-shell\.panel-open \{([^}]*)\}", css)
    assert opened and "var(--spine-rail-width) minmax(0, 1fr)" in opened[1]
    assert "body.panel-open .view { margin-right: var(--panel-width); }" in css
    assert "shell.classList.add('panel-open')" in script and "IntersectionObserver" in script
    assert "e.key === 'Escape'" in script and "if (shown === href) close()" in script


def test_prose_is_never_narrower_than_its_column(base: str) -> None:
    css = _get(base + "/static/app.css")
    prose = re.search(r"\n\.prose \{([^}]*)\}", css)
    assert prose and "max-width: none" in prose[1]
    assert "--col: 95ch" in css and "66ch" not in css and "74ch" not in css
    assert not re.search(r"\.prose[^{}]*\{[^}]*max-width: (?!none)", css)


def test_cites_are_numbered_and_lead_to_their_source(base: str) -> None:
    content = _content(_get(base + "/r/1"))
    cites = re.findall(
        r"<a class='k-fn' href='([^']+)' aria-label='Source (\d+)'>\[(\d+)\]</a>", content
    )
    assert [(href, n) for href, n, _ in cites] == [
        ("/s/f5", "1"), ("/s/p1", "2"), ("/c/ACME#t-growth", "3"), ("/s/p1", "2"),
        ("/s/f20", "4"), ("/s/f5", "1"),
    ]  # fmt: skip
    assert all(said == shown for _, said, shown in cites)
    panel = content[content.index("<template id='panel-rule-growth'") :]
    assert "Revenue growth stays above 10%" in panel and "met" in panel
    assert not re.search(r"\b[fps]\d+\b|\bt:\w|the packet", _words(content))


def test_audit_never_shows_an_unasked_count_as_zero(store: KernelStore, tmp_path: Path) -> None:
    loose = store.artifact_by_id(5)
    assert loose is not None
    audit = {a.label: a.value for a in reader_v4.edition(store, loose)}
    assert audit["Segment breaks"] == "Not checked" and audit["Basis"] == "Not checked"
    page = _content(reader.artifact_page(store, 5, tmp_path))
    assert "spine-item" not in page and "No heading here." in page
    store.insert_rows(
        "artifacts",
        [{"id": 9, "issuer_id": 2, "kind": "research_memo", "period_end": None, "body_md": "Text.",
          "citations_json": "{}", "input_sha256": "9", "verification": "gate-v11",
          "created_at": "2026-11-01"}],
    )  # fmt: skip
    asked = store.artifact_by_id(9)
    assert asked is not None
    audit = {a.label: a.value for a in reader_v4.edition(store, asked)}
    assert audit["Segment breaks"] == "0" and audit["Basis"] == "Not stated"


def test_the_audit_links_each_open_question_to_the_page_that_answers_it(
    store: KernelStore,
) -> None:
    row = store.artifact_by_id(1)
    assert row is not None
    quiet = {a.label for a in reader_v4.edition(store, row)}
    assert not quiet & {"Red-team open", "Open questions"}
    store.begin()
    store.insert_rows(
        "journal",
        [{"issuer_id": 1, "kind": "question", "body": "Why?", "created_at": "2026-11-01",
          "status": status, "detail_json": json.dumps({"source": source})}
         for status, source in (("open", "red_team"), ("open", "red_team"), ("open", "owner"),
                                ("resolved", "red_team"))],
    )  # fmt: skip
    store.commit()
    review.add(store, "Which rule?", link="/c/ACME")
    review.add(store, "Which peer?", link="/c/BETA")
    found = {a.label: a for a in reader_v4.edition(store, row)}
    assert found["Red-team open"] == ("Red-team open", "2", True, "triage")
    assert found["Open questions"] == ("Open questions", "1", True, "review")
    assert "Open review" not in found


def test_heading_ids_are_unique_and_stable() -> None:
    body = "### Early [f:1]\n\n## Same\n\n### Same\n\n## Same\n\n### **Late**\n"
    outline: list[reader_v4.Heading] = []
    first = reader.markdown(body, outline)
    assert [h.slug for h in outline] == ["early", "same", "same-2", "same-3", "late"]
    assert outline[0].text == "Early" and outline[-1].text == "Late"
    assert first.count("<section") == first.count("</section>") == 5
    assert first == reader.markdown(body, [])
    plain = reader.markdown(body)
    assert "id=" not in plain and "<section" not in plain


def test_a_shared_number_opens_the_conversation_and_a_free_one_the_report(
    base: str, db: Path
) -> None:
    assert "<div class='report-shell'>" in _get(base + "/a/1")
    kernel = KernelStore.open(db)
    kernel.add_conversation("ACME", [{"role": "user", "body": "Why?"}])  # conversation 1
    kernel.close()
    assert "Follow up (ACME)" in _get(base + "/a/1")
    assert "<div class='report-shell'>" in _get(base + "/r/1")
    with pytest.raises(urllib.error.HTTPError):
        _get(base + "/a/77")


def test_the_side_panel_leaves_the_write_form_on_the_source_page(base: str) -> None:
    page = _get(base + "/s/f1")
    kept = page[page.index("<div data-audit-only>") :]
    assert "action='/fact/1/override'" in kept
    assert "[data-audit-only]" in reader_style.shell_js()


# --- shell: rail, section bar, tables, tabs --------------------------------------------------


def test_the_rail_choice_is_restored_before_the_first_paint(base: str) -> None:
    page = _get(base + "/")
    first = "<script src='/static/theme.js'></script>"  # not deferred, and before the styles
    assert first in page[: page.index("<link rel='stylesheet'")]
    early = _get(base + "/static/theme.js")
    assert "localStorage.getItem('counterread-rail')" in early and "'rail-min'" in early
    script = reader_style.shell_js()
    assert "document.documentElement.classList.toggle('rail-min')" in script
    assert "localStorage.setItem('counterread-rail'" in script
    css = reader_style.shell_css()
    assert ":root.rail-min { --sidebar-width: var(--sidebar-collapsed-width); }" in css
    for name in ("Home", "Risk", "Library", "Explorer", "Trust"):  # named when only icons show
        assert re.search(rf"title='{name}' aria-label='{name}'><svg", page)


def test_the_shell_runtime_sorts_filters_and_tabs() -> None:
    script = reader_style.shell_js()
    assert "if (!a || !c) return !a - !c;" in script  # absent last, whichever way it sorts
    assert "Number.isFinite(x) && Number.isFinite(y)" in script and "x - y" in script
    for hook in ("data-filter-group", "data-table-search", "data-filter-trigger", "data-tab-panel",
                 "hashchange", "ArrowRight", ".secbar a"):  # fmt: skip
        assert hook in script, hook


# --- Home ------------------------------------------------------------------------------------


def _series(key: str, value: float, on: str, **more: Any) -> dict[str, Any]:
    kind = key.partition(":")[0]
    row: dict[str, Any] = {
        "series_key": key, "ticker": "BOOK" if kind == "weight" else key.split(":")[1],
        "kind": kind, "value": value, "observed_on": on, "unit": "ratio", "currency": "USD",
        "publisher": "test", "captured_at": f"{on}T00:00:00+00:00",
    }  # fmt: skip
    return row | more


def _row(page: str, ticker: str) -> str:
    return page.split(f"<tr data-href='/c/{ticker}'", 1)[1].split("</tr>", 1)[0]


def _values(row: str) -> list[str]:
    return re.findall(r"<td[^>]* data-v='([^']*)'", row)


def test_home_says_what_is_not_stored(base: str) -> None:
    page = _content(_get(base + "/"))
    strip = _words(page[page.index("<dl class='strip'") : page.index("</dl>")])
    assert strip == (
        "Active Book — 1 holding Passive + Cash — No weights stored "
        "Thesis Pressure 0 of 1 0 broken · 0 pressured"
    )
    assert "0.0%" not in page and "$0" not in page and "Disclosure changes" not in page
    row = _row(page, "ACME")
    assert _values(row)[1:3] == ["", ""]  # no weight and no target: a dash, sorted last
    assert "href='/r/4'>Dec 2026</a>" in row and "href='/r/3'>Sep 2026</a>" in row
    assert "href='/r/1'>Sep 2026</a>" in row and "/r/2" not in row
    assert "href='/c/ACME#dcf'" in row and "dcf push --ticker ACME" in html.unescape(row)


def test_home_ranks_the_book_and_reads_the_gap_against_the_price(
    store: KernelStore, tmp_path: Path
) -> None:
    root, base_value = tmp_path / "holdings", dcf.latest(store, "ACME")
    assert base_value is not None
    fair, today = float(base_value["value"]), dt.date.today().isoformat()
    for ticker in ("LOWW", "BIGG"):
        store.ensure_issuer(ticker, list_type="portfolio")
    store.commit()
    store.add_series([
        *(_series(f"weight:{t}", w, today)
          for t, w in (("ACME", 0.10), ("BIGG", 0.25), ("VTI", 0.40), ("SGOV", 0.08))),
        _series("price:ACME", fair * 2, today),
        _series("price:BIGG", 38.1, "2026-11-02", currency="HKD"),
    ])  # fmt: skip
    store.insert_rows(
        "decisions",
        [{"issuer_id": 1, "decided_on": "2026-11-01", "action": "size", "status": "active",
          "target_weight_pct": 12.0, "created_at": "2026-11-01"}],
    )  # fmt: skip
    store.insert_rows(
        "thesis_checks",
        [{"issuer_id": store.issuer_id("BIGG"), "checked_at": "2026-11-01", "line_key": key,
          "status": status, "period_end": "2026-09-30", "citations_json": "{}"}
         for key, status in (("r", "broken"), ("case", "broken"))],
    )  # fmt: skip
    store.commit()
    page = _content(reader.today(store, "2026-09-30", root))
    assert "href='#portfolio'" not in page  # the section bar is in the shell, above the content
    strip = _words(page[page.index("<dl class='strip'") : page.index("</dl>")])
    assert "Active Book 35.0% 3 holdings" in strip
    assert "Passive + Cash 48.0% 40.0% funds · 8.0% cash" in strip
    assert "Thesis Pressure 1 of 3 1 broken · 0 pressured · 1 not judged" in strip
    assert "data-filter-trigger='pressure' data-filter-for='portfolio'" in page
    table = page[page.index("id='portfolio'") : page.index("id='pipeline'")]
    assert re.findall(r"<tr data-href='/c/(\w+)'", table) == ["BIGG", "ACME", "LOWW"]
    for name in ("All (3)", "Broken / Pressured (1)", "Stretched vs DCF (1)", "Has Brief (1)"):
        assert f">{name}</button>" in table
    acme, bigg = _row(table, "ACME"), _row(table, "BIGG")
    assert "data-tags='stretched brief'" in acme and "data-tags='pressure'" in bigg
    # twice the fair value is 50% below the price, never "100% overvalued"
    assert ">-50.0%</td>" in acme and "-50.0" in _values(acme) and ">-2.0 pp</td>" in acme
    assert "HKD 38.10" in bigg and "<span class='sub'>Nov 2</span>" in bigg
    assert "<span class='k-pill k-pill-bad'>broken</span>" in bigg
    assert "<span class='k-state'>intact</span>" in acme
    assert "No stored weight for LOWW." in table
    whole = reader.today(store, "2026-09-30", root)
    named = re.search(r"<nav class='secbar'[^>]*>(.*?)</nav>", whole)
    assert named and re.findall(r"href='([^']+)'", named[1]) == ["#portfolio", "#pipeline"]


def _dcf_against(store: KernelStore, ratio: float) -> None:
    """Price ACME today so that its DCF is ``ratio`` times the price."""
    run = dcf.latest(store, "ACME")
    assert run is not None
    today = dt.date.today().isoformat()
    store.add_series([_series("price:ACME", float(run["value"]) / ratio, today)])
    store.commit()


def test_a_dcf_the_owner_has_not_reviewed_is_compared_with_nothing(
    store: KernelStore, tmp_path: Path
) -> None:
    """The latch Risk uses: the value shows, and its gap, tag and upside do not."""
    root, today = tmp_path / "holdings", dt.date.today().isoformat()

    def pages() -> tuple[str, str]:
        home = _content(reader.today(store, "2026-09-30", root))
        return _row(home[home.index("id='portfolio'") :], "ACME"), _content(
            reader.company(store, "ACME", root)
        )

    row, _ = pages()
    assert ">No price to judge</span>" in row
    _dcf_against(store, 0.3)  # 70% below the price
    row, hub = pages()
    assert risk.dcf_flags(store, ["ACME"], today)["unreviewed"] == ["ACME"]
    assert risk.upside(store, "ACME", today) is None
    assert ">Not reviewed</span>" in row and "stretched" not in row and "-70.0%" not in row
    strip = hub[hub.index("<dl class='strip six'") : hub.index("</dl>")]
    assert "Not reviewed" in strip and "vs price" not in strip
    head = hub[hub.index("<section id='dcf'") :].split("<details", 1)[0]
    assert "Not reviewed" in head and "with no sign-off" in head and "[s:" not in head
    home = _content(reader.today(store, "2026-09-30", root))
    assert "No DCF gap is shown for ACME until you sign the model off." in home
    assert "Not reviewed" in _row(reader_v4.library(store, root), "ACME")
    waiting = {"trades": 0, "challenges": 0, "alerts": 0}
    found = {i.title: i for i in reader_v4.issues(store, root, waiting)}
    assert found["1 DCF model waits for your sign-off"].bucket == reader_v4.OWNER

    dcf.signoff(store, "ACME", "A long runway", on=today, save_run=True)
    row, hub = pages()
    assert ">-70.0%</td>" in row and "data-tags='stretched brief'" in row
    assert "-70.0% vs price" in hub and "Signed off" in hub and "A long runway" in hub
    titles = [i.title for i in reader_v4.issues(store, root, waiting)]
    assert not any("sign-off" in t for t in titles)
    assert reader_v4.step_name("dcf_signoff:ACME") == "DCF sign-off"


def test_the_hub_says_when_an_exit_multiple_needs_a_second_look(
    store: KernelStore, tmp_path: Path
) -> None:
    def head() -> str:
        return _words(reader_v4.dcf_summary(store, 1, "ACME"))

    for multiple in (4.0, 40.0):
        dcf.edit(store, "ACME", {"exit_multiple": str(multiple)}, on="2026-11-02")
    run = dcf.latest(store, "ACME")
    assert run is not None
    checks = dcf.terminal_checks(json.loads(run["detail_json"]))
    assert checks and checks["fade_check"] == "REVIEW" == checks["implied_g_check"]
    said = head()
    assert "End value to review The 40.0x exit multiple needs" in said
    assert "above the Treasury yield and is outside" in said and "standard assumptions" in said
    assert "Largest step: end value and case weights, +$" in said
    assert "End value to review" in _content(reader.company(store, "ACME", tmp_path / "holdings"))


def test_the_pipeline_has_two_tabs_with_working_forms(base: str) -> None:
    page = _content(_get(base + "/"))
    assert "data-tab='evals' aria-controls='evals' aria-selected='true'>Evaluation (1)" in page
    assert "data-tab='watch' aria-controls='watch' aria-selected='false'>Watchlist (1)" in page
    evals, watch = page.split("<div id='watch'", 1)
    assert watch.startswith(
        " role='tabpanel' data-tab-panel='watch' aria-labelledby='tab-watch' hidden>"
    )
    beta = _row(evals, "BETA")
    assert "0Q rev, 0 calls" in beta and beta.count("action='/l/") == 2
    wch = _row(watch, "WCH")
    assert (
        "Gross margin &lt;ramp&gt;" in wch and "Nov 1, 2026" in wch and ">Promote</button>" in wch
    )
    for name in ("evaluation", "watchlist"):
        assert f"action='/l/add'><input type='hidden' name='list' value='{name}'>" in page


def _submit(url: str, form: dict[str, str], origin: str) -> tuple[int, str]:
    """The status of a form post, and where its redirect leads."""

    class Stay(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args: object, **kwargs: object) -> None:
            return None

    data = urllib.parse.urlencode(form).encode()
    request = urllib.request.Request(url, data=data)
    request.add_header("Origin", origin)
    try:
        with urllib.request.build_opener(Stay).open(request) as response:
            return response.status, ""
    except urllib.error.HTTPError as error:
        return error.code, error.headers.get("Location", "")


def _move(base: str, form: dict[str, str], origin: str | None = None) -> tuple[int, str]:
    return _submit(base + "/l/move", form, origin or base)


def test_a_name_moves_between_the_lists_in_one_step_with_its_note(base: str, db: Path) -> None:
    def lists() -> list[list[tuple[str, str]]]:
        kernel = KernelStore.open(db)
        try:
            return [
                [(str(r["ticker"]), str(r["note"])) for r in kernel.owner_list(name)]
                for name in ("evaluation", "watchlist")
            ]
        finally:
            kernel.close()

    before = lists()
    move = {"ticker": "WCH", "from": "watchlist", "to": "evaluation", "next": "/#watch"}
    assert _move(base, move, "https://evil.example")[0] == 403
    for bad in (
        {"to": "portfolio"},
        {"from": "evaluation"},  # not on that list, and both ends the same
        {"ticker": "NONE"},
        {"ticker": ""},
    ):
        assert _move(base, move | bad)[0] == 400
    assert lists() == before  # a refused move changes neither list
    assert _move(base, move) == (303, "/#watch")
    assert lists() == [[("BETA", "Cheap on cash flow"), ("WCH", "Gross margin <ramp>")], []]
    back = {"ticker": "wch", "from": "evaluation", "to": "watchlist", "next": "//evil.example"}
    assert _move(base, back) == (303, "/")
    assert lists() == before


# --- company hub -----------------------------------------------------------------------------


def test_the_hub_links_its_reports_and_repeats_none_of_their_prose(base: str) -> None:
    page = _get(base + "/c/ACME")
    ctx = page[page.index("<nav class='ctx'") :].split("</nav>", 1)[0]
    assert "<a href='/c/ACME' aria-current='true'>Hub</a>" in ctx
    assert re.findall(r"href='([^']+)'", ctx) == ["/c/ACME", "/r/4", "/r/3", "/r/1", "#dcf"]
    report = _get(base + "/r/1")
    ctx = report[report.index("<nav class='ctx'") :].split("</nav>", 1)[0]
    assert re.search(r"href='/r/1'[^>]* aria-current='true'>Brief</a>", ctx)
    assert "href='/c/ACME#dcf'" in ctx
    assert "<nav class='ctx'" not in _get(base + "/r/5")  # a report on no company
    named = re.search(r"<nav class='secbar'[^>]*>(.*?)</nav>", page)
    assert named and re.findall(r"href='#([^']+)'", named[1]) == [
        "reports", "rules", "decisions", "red-team", "commitments", "segments", "tools",
    ]  # fmt: skip
    body = _content(page)
    for prose in ("New.", "Old.", "Next.", "The case in brief", "Disclosure changes"):
        assert prose not in body
    strip = body[body.index("<dl class='strip six'") : body.index("</dl>")]
    assert re.findall(r"<dt>([^<]+)</dt>", strip) == [
        "Price", "Weight", "Thesis", "DCF base &amp; gap", "Forward P/E", "Stored evidence",
    ]  # fmt: skip
    assert "5Q rev" in strip and "No price stored" in strip and "0.0%" not in strip
    grid = body[body.index("<table class='q4'>") :].split("</table>", 1)[0]
    assert re.findall(r"<th scope='col'>([^<]+)<", grid) == [
        "Report", "Dec 2025", "Mar 2026", "Jun 2026", "Sep 2026", "Next print: Dec 2026",
    ]  # fmt: skip
    assert re.findall(r"<td data-href='([^']+)'>", grid) == ["/r/4", "/r/2", "/r/3"]
    assert "Not due yet" in grid and grid.count("Not written") == 6
    assert "data-href='/r/1'><a class='k-btn k-btn-primary'" in body  # the brief's card


def test_one_quarter_with_two_dates_takes_one_column(store: KernelStore, tmp_path: Path) -> None:
    store.begin()
    store.ensure_issuer("WEEK", list_type="portfolio")
    issuer = store.issuer_id("WEEK")
    store.insert_rows(
        "artifacts",
        [{"id": 50 + n, "issuer_id": issuer, "kind": kind, "period_end": end, "body_md": "Text.",
          "citations_json": "{}", "input_sha256": str(n), "verification": "v",
          "created_at": f"2026-11-0{n + 1}"}
         for n, (kind, end) in enumerate((
             ("pre_earnings_brief", "2026-10-31"), ("post_earnings_readout", "2026-10-31"),
             ("post_earnings_readout", "2026-11-01"), ("post_earnings_readout", "2026-08-02"),
             ("post_earnings_readout", "2024-08-04"), ("exec_pay", "2026-10-31")))],
    )  # fmt: skip
    store.commit()
    page = _content(reader.company(store, "WEEK", tmp_path))
    grid = page[page.index("<table class='q4'>") :].split("</table>", 1)[0]
    assert re.findall(r"<th scope='col'>([^<]+)<", grid)[1:] == [
        "Jan 2026", "Apr 2026", "Jul 2026", "Oct 2026", "Next print: Jan 2027",
    ]  # fmt: skip
    assert "Ended Oct 31 / Nov 1" in grid
    # the newest version stands for the quarter; no stored report is left without a link
    assert re.findall(r"<td data-href='([^']+)'>", grid) == ["/r/50", "/r/53", "/r/52"]
    older = page.split("Older &amp; other reports", 1)[1].split("</details>", 1)[0]
    assert set(re.findall(r"href='(/r/\d+)'", older)) == {"/r/51", "/r/54", "/r/55"}
    assert "Executive pay review" in older
    assert "python -m kernel research --ticker WEEK" in html.unescape(page)


def test_a_rule_row_opens_its_reading_and_names_no_stored_key(base: str, db: Path) -> None:
    kernel = KernelStore.open(db)
    kernel.begin()
    for end, value, ident in (("2026-09-30", 8.5, 5), ("2026-06-30", 12.0, 4)):
        kernel.put_thesis_check(
            {"issuer_id": 1, "checked_at": "2026-11-02", "line_key": "growth", "period_end": end,
             "status": "broken" if value < 10 else "met", "reason": "1_consecutive_quarters_breach",
             "citations_json": json.dumps({"quarters": [[end, "Q3", value, ident]],
                                           "source": "calc:revenue_yoy"})}
        )  # fmt: skip
    kernel.commit()
    kernel.close()
    page = _content(_get(base + "/c/ACME"))
    rules = page[page.index("<section id='rules'>") : page.index("<section id='decisions'>")]
    assert "1 broken · 0 on watch · 0 met · 0 not judged" in rules and "id='t-case'" in rules
    row = rules.split("<tr id='t-growth' data-panel='panel-hub-rule-growth'>", 1)[1]
    row = row.split("</tr>", 1)[0]
    assert "k-pill-bad'>broken" in row and "below 10.00%" in row and "href='/s/f5'>Sep 2026" in row
    assert _values(row)[2:] == ["8.5", "12.0"]
    panel = rules.split("<template id='panel-hub-rule-growth'", 1)[1].split("</template>", 1)[0]
    assert "Revenue growth stays above 10%" in panel and ">Source audit</a>" in panel
    seen, folded = panel.split("Technical details", 1)
    assert "calc:revenue_yoy" in folded and not STORED_KEY.search(html.unescape(seen))
    assert (
        "Changed since the quarter before: Revenue growth stays above 10% (met → broken)" in rules
    )


def test_a_finding_reads_in_plain_words_and_keeps_its_stored_text_folded(
    base: str, db: Path
) -> None:
    """The naked-position notice, the guard findings and a rule's side panel."""
    bare = (
        "no guard is ok (1 not_disclosed); bear case 100.00 is at or above the price 100.00 [s:123]"
    )
    whys = {
        "growth": "fin:revenue is stored only as FY periods, never per quarter",
        "margin": "the kernel cannot evaluate it: not_reported: fin:ebitda",
        "cash": "the kernel cannot evaluate it: not_reported: no kernel formula for yoy@1:fin:capex",
        "seats": "breaches in all 8 quarters with a value",
    }
    reason = "no_formula: calc:custom_ratio"
    note = "basis break (2026-06-30): fin:revenue <restated> [f:5]"
    flagged = [
        {"ticker": "ACME", "rule_id": rule, "verdict": "unreachable", "why": why, "hits": [],
         "values": [None] * 8, "quarters": list(ENDS)}
        for rule, why in whys.items()
    ]  # fmt: skip
    kernel = KernelStore.open(db)
    kernel.begin()
    kernel.insert_rows(
        "runs",
        [_run(guards.JOB, "ok", 0.1, tickers=["ACME"], flagged=flagged, naked={"ACME": bare})],
    )
    kernel.put_thesis_check(
        {"issuer_id": 1, "checked_at": "2026-11-02", "line_key": "growth",
         "period_end": "2026-09-30", "status": "watch", "reason": reason,
         "citations_json": json.dumps({"quarters": [], "source": "none", "note": note})}
    )  # fmt: skip
    kernel.commit()
    kernel.close()
    page = _content(_get(base + "/c/ACME"))
    panel = page.split("<template id='panel-hub-rule-growth'", 1)[1].split("</template>", 1)[0]
    guard = page.split("Guard check (4)", 1)[1].split("</section>", 1)[0]
    folded = r"<details class='qdrawer'>.*?</details>"
    for part, links, words, stored in (
        (panel, ["f5"], ["no formula: Custom ratio", "Revenue <restated> source"], [reason, note]),
        (
            guard,
            ["s123"],
            ["(1 not disclosed)", "Revenue is stored only as FY periods", "not reported: EBITDA",
             "not reported: no formula for Capex growth"],
            [bare, *(why for rule, why in whys.items() if rule != "seats")],
        ),
    ):  # fmt: skip
        seen, kept = re.sub(folded, "", part, flags=re.S), "".join(re.findall(folded, part, re.S))
        assert re.findall(r"<a href='/s/(\w+)'>source</a>", seen) == links
        said = _words(seen)
        assert all(word in said for word in words), said
        assert not STORED_KEY.search(said) and not re.search(r"\w_\w|\[[sfpd]:|@1", said), said
        assert "Technical details" in kept and "Technical details" not in seen
        assert all(f"<code class='wrap'>{html.escape(raw)}</code>" in kept for raw in stored)
    assert guard.count(whys["seats"]) == 1  # already plain: not said twice
    rest = re.sub(folded, "", page, flags=re.S)
    for raw in ("fin:revenue", "fin:ebitda", "calc:custom_ratio", "not_disclosed", "no_formula",
                "not_reported", "[s:123]", "[f:5]"):  # fmt: skip
        assert raw not in rest, raw


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("<script>alert(1)</script> [s:123]",
         "&lt;script&gt;alert(1)&lt;/script&gt; <a href='/s/s123'>source</a>"),
        ("[s:1'><b>] [x:5] [d:7]", "[s:1&#x27;&gt;&lt;b&gt;] [x:5] <a href='/s/d7'>source</a>"),
        ("kpi:ACME:seats, then fin:gross_profit.", "Paid &lt;seats&gt;, then Gross profit."),
        ("needs ttm_ratio@1:kpi:ACME:seats/fin:revenue",
         "needs Paid &lt;seats&gt; as a share of revenue, last four quarters"),
        ("claim:segment:revenue[product=<b>] fell", "&lt;b&gt; revenue fell"),
        ("quarter_2_of_3: prior_quarter_no_value", "quarter 2 of 3: prior quarter no value"),
        ("https://a.example/not_reported?x=no_data and a_b.json",
         "https://a.example/not_reported?x=no_data and a_b.json"),
        ("Revenue: up 5%, ratio 3:1 at 10:30", "Revenue: up 5%, ratio 3:1 at 10:30"),
    ],
)  # fmt: skip
def test_plain_text_escapes_what_it_does_not_build(text: str, shown: str) -> None:
    said = reader_v4.plain_text(text, {"kpi:ACME:seats": "Paid <seats>"})
    assert said == shown
    assert bool(reader_v4.stored_text(text, said)) is (said != html.escape(text))


# customers added: 5.5M, 5.1M, 4.5M
CUSTOMERS: dict[str, float] = dict(zip(ENDS[1:], (110e6, 115.5e6, 120.6e6, 125.1e6), strict=True))
REACH = {ENDS[2]: 60.0, ENDS[3]: 61.0, ENDS[4]: 62.0}


def _compound(
    store: KernelStore, root: Path, *, op: str = "and", reach_quarters: int = 1,
    customers: dict[str, float] = CUSTOMERS,
) -> None:  # fmt: skip
    """ACME with a soft rule over two metrics, as NU's: customers added, and a share. Judged for
    the last quarter and the one before it."""
    parts = [
        {"type": "series_below", "params": {"metric": "Total customers (millions)", "source": "kpi",
                                            "derived": "delta", "threshold": 5.0, "periods": 1}},
        {"type": "series_below", "params": {"metric": "Brazil penetration", "source": "kpi",
                                            "threshold": 65.0, "periods": reach_quarters}},
    ]  # fmt: skip
    rule = {"name": "net_adds_and_reach", "description": "Growth at home runs out",
            "predicate": {"type": "compound", "params": {"op": op, "predicates": parts}}}  # fmt: skip
    path = root / "ACME.json"
    document = json.loads(path.read_text("utf-8")) | {"break_rules_soft": [rule]}
    path.write_text(json.dumps(document), encoding="utf-8")
    store.begin()
    store.insert_rows(
        "metrics",
        [{"key": f"kpi:ACME:{key}", "family": "kpi", "label": label, "issuer_id": 1}
         for key, label in (("customers", "Total customers (millions)"),
                            ("reach", "Brazil penetration"))],
    )  # fmt: skip
    store.insert_rows(
        "facts",
        [_fact(first + i, 1, f"kpi:ACME:{key}", end, value, unit=unit, currency=None)
         for first, key, unit, held in ((100, "customers", "count", customers),
                                        (110, "reach", "percent", REACH))
         for i, (end, value) in enumerate(held.items())],
    )  # fmt: skip
    store.commit()
    owner = thesis.get("ACME", root)
    for end in ENDS[3:]:
        thesis.check(store, "ACME", end, owner)


def _compound_row(store: KernelStore, root: Path) -> tuple[list[str], str, str]:
    """The Latest and Quarter before cells (a part to a line), the row, and its panel."""
    page = _content(reader.company(store, "ACME", root))
    row = page.split("<tr id='t-net_adds_and_reach'", 1)[1].split("</tr>", 1)[0]
    cells = re.findall(r"<td class='num' data-v='([^']*)'>(.*?)</td>", row)
    assert [value for value, _ in cells] == ["", ""]  # two metrics have no one place in a sort
    panel = page.split("<template id='panel-hub-rule-net-adds-and-reach'", 1)[1]
    return [_words(shown) for _, shown in cells], row, panel.split("</template>", 1)[0]


def test_a_compound_rule_shows_each_part_in_its_own_unit(
    store: KernelStore, tmp_path: Path
) -> None:
    _compound(store, tmp_path / "holdings")
    cells, row, panel = _compound_row(store, tmp_path / "holdings")
    # one quarter a part: the second stored value is the other metric, never the quarter before
    assert cells == ["4.5M 62.00%", "5.1M 61.00%"]
    assert "4.50%" not in row + panel and "Watch only: below 5.0M and below 65.00%" in row
    assert "title='Total customers (millions), change from the quarter before'>4.5M<" in row
    said, stored = panel.split("Technical details", 1)
    adds, reach = (_words(part) for part in said.split("<h3>")[1:])
    assert "Latest 4.5M, Sep 30, 2026 Quarter before 5.1M, Jun 30, 2026 Limit below 5.0M" in adds
    assert "Latest 62.00%, Sep 30, 2026 Quarter before 61.00%, Jun 30, 2026" in reach
    assert "On watch when every part is past its limit" in _words(said)
    assert "net_adds_and_reach" not in said and "net_adds_and_reach.1" in stored
    assert "href='/s/f112'>Sep 2026</a>" in said


def test_a_compound_part_takes_its_own_earlier_quarter_and_keeps_its_gap(
    store: KernelStore, tmp_path: Path
) -> None:
    held = {end: value for end, value in CUSTOMERS.items() if end != ENDS[4]}
    _compound(store, tmp_path / "holdings", op="or", reach_quarters=2, customers=held)
    cells, row, panel = _compound_row(store, tmp_path / "holdings")
    # customers are not in yet: a dash, and the share is not moved up into their place
    assert cells == ["— 62.00%", "5.1M 61.00%"]
    assert "not judged" in panel and "No value for this quarter" in panel
    assert row.count("href='/s/f") == 2  # the share's two quarters


def test_a_compound_check_from_before_a_thesis_change_shows_no_reading(
    store: KernelStore, tmp_path: Path
) -> None:
    path = tmp_path / "holdings" / "ACME.json"
    _compound(store, path.parent)
    document = json.loads(path.read_text("utf-8"))
    document["break_rules_soft"][0]["predicate"]["params"]["predicates"].reverse()
    path.write_text(json.dumps(document), encoding="utf-8")
    cells, row, panel = _compound_row(store, path.parent)
    assert cells == ["—", "—"] and row.count("href='/s/f") == 2  # the sources stay in reach
    assert "does not say which figure belongs to which part" in panel


@pytest.mark.parametrize(("before", "moved"), [("2026-06-30", True), ("2026-03-31", False)])
def test_only_the_next_quarter_is_called_the_quarter_before(
    store: KernelStore, tmp_path: Path, before: str, moved: bool
) -> None:
    store.begin()
    store.put_thesis_check(
        {"issuer_id": 1, "checked_at": "2026-08-01", "line_key": "growth", "period_end": before,
         "status": "broken", "unit": "percent",
         "citations_json": json.dumps({"quarters": [[before, "Q2", 8.0, 4]]})}
    )  # fmt: skip
    store.commit()
    page = _content(reader.company(store, "ACME", tmp_path / "holdings"))
    row = page.split("<tr id='t-growth'", 1)[1].split("</tr>", 1)[0]
    assert ("Changed since the quarter before" in page) is moved
    assert ("8.00%" in row) is moved


def test_the_forward_multiple_and_its_peers_are_the_stored_ones(
    store: KernelStore, tmp_path: Path
) -> None:
    root, today = tmp_path / "holdings", dt.date.today()

    def shown() -> tuple[str, str, str]:
        home = _row(_content(reader.today(store, "2026-09-30", root)), "ACME")
        hub = _content(reader.company(store, "ACME", root))
        strip = _words(hub[hub.index("<dl class='strip six'") : hub.index("</dl>")])
        tile = strip.split("Forward P/E ", 1)[1].split(" Stored evidence", 1)[0]
        peers = hub[hub.index("Valuation &amp; peers") :]
        return _values(home)[5], tile, _words(peers.split("</table>", 1)[0])

    assert shown()[:2] == ("", "— No peer median")
    old = (today - dt.timedelta(days=risk.KERNEL_RATIO_DAYS + 5)).isoformat()
    store.add_series([_series("valuation:ACME:forward_pe", 19.0, old, unit="x")])
    assert shown()[:2] == ("19.0", "19.0x No peer median")  # old, yet the only one
    published = json.dumps({"forward_pe": 23.5})
    store.add_series([
        _series("multiples:ACME", 23.5, today.isoformat(), kind="valuation", detail_json=published)
    ])  # fmt: skip
    assert shown()[:2] == ("23.5", "23.5x No peer median")  # the publisher's is newer
    store.add_series([
        _series("valuation:ACME:forward_pe", 21.4, today.isoformat(), unit="x"),
        _series("valuation:ACME:peer_forward_pe_median", 27.2, today.isoformat(), unit="x"),
        _series("valuation:ACME:fcf_yield", 0.041, today.isoformat()),
    ])  # fmt: skip
    home, tile, table = shown()
    assert (home, tile) == ("21.4", "21.4x Peers 27.2x")  # the kernel's own, while it is fresh
    assert "Forward P/E 21.4x 27.2x" in table and "Free cash flow yield 4.1% —" in table


def test_only_a_marked_section_opens_its_drawer_for_a_link(base: str) -> None:
    script = reader_style.shell_js()
    assert "spot.matches('[data-unfold]') ? $(':scope > details', spot) : null" in script
    assert "try { id = decodeURIComponent(id); } catch {}" in script  # ``#%`` stops nothing
    assert script.count("decodeURIComponent") == 1
    for path in PAGES:
        page = _content(_get(base + path))
        marked = re.findall(r"<[^>]*data-unfold[^>]*>", page)
        assert marked == (["<section id='dcf' data-unfold>"] if path.startswith("/c/") else []), (
            path
        )


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node to run the shell script")
def test_the_shell_runs_its_arrival_and_its_sort() -> None:
    """The two parts of the shell script that need no layout, run as they ship."""
    script = reader_style.shell_js()
    arrive = script[script.index("const target = ()") : script.index("arrive();")]
    compare = script[script.index("const compare = (") : script.index("heads.forEach((th, i)")]
    stub = """
      const $ = (q, from) => from.own;
      const place = (marked, own, around) => ({ own, closest: () => around || null,
        matches: (q) => q === '[data-unfold]' && marked, scrollIntoView: () => {} });
      const drawers = { bar: { open: false }, dcf: { open: false }, around: { open: false } };
      const places = { tools: place(false, drawers.bar), dcf: place(true, drawers.dcf),
        inner: place(false, null, drawers.around) };
      const document = { getElementById: (id) => places[id] || null }, location = { hash: '' };
      const seen = [];
    """
    run = """
      for (const hash of ['', '#%', '#none', '#tools', '#dcf', '#inner']) {
        location.hash = hash;
        arrive();
        seen.push(Object.keys(drawers).filter((d) => drawers[d].open).join());
      }
      const sorted = (values, sign) => [...values].sort((a, c) => compare(a, c, sign));
      const sizes = ['trade 900.00', '', 'target 12.00', 'target 4.50', 'trade 12500.00'];
      const gaps = ['-5.0', '', '18.5', '-25.0'];
      console.log(JSON.stringify([seen, sorted(sizes, 1), sorted(gaps, 1), sorted(gaps, -1)]));
    """
    done = subprocess.run(
        ["node", "-e", stub + arrive + compare + run], capture_output=True, text=True, check=True
    )
    assert json.loads(done.stdout) == [
        ["", "", "", "", "dcf", "dcf,around"],  # the section bar's links open nothing
        ["target 4.50", "target 12.00", "trade 900.00", "trade 12500.00", ""],
        ["-25.0", "-5.0", "18.5", ""],
        ["18.5", "-5.0", "-25.0", ""],
    ]


def test_a_target_weight_and_a_trade_amount_do_not_sort_as_one_scale(
    store: KernelStore, tmp_path: Path
) -> None:
    store.begin()
    store.insert_rows(
        "decisions",
        [{"issuer_id": 1, "decided_on": f"2026-10-0{n}", "action": "size", "status": "active",
          "target_weight_pct": target, "size_usd": dollars, "created_at": "2026-10-01"}
         for n, (target, dollars) in enumerate(((12.0, None), (None, 50.0), (4.5, 900.0),
                                                (None, None)), 1)],
    )  # fmt: skip
    store.commit()
    page = _content(reader.company(store, "ACME", tmp_path / "holdings"))
    calls = page[page.index("<section id='decisions'>") : page.index("<section id='red-team'>")]
    sizes = [_values(row)[1] for row in calls.split("<tr data-panel=")[1:]]
    assert sorted(sizes) == ["", "target 12.00", "target 4.50", "trade 50.00"]


def test_the_hub_sends_alerts_to_triage_and_answers_a_challenge_in_place(
    base: str, db: Path
) -> None:
    kernel = KernelStore.open(db)
    kernel.begin()
    kernel.insert_rows(
        "alerts",
        [{"issuer_id": 1, "kind": "disclosure:item_removed", "body": "A quiet change. [q:2026-09-30]",
          "created_at": _stamp(1)}],
    )  # fmt: skip
    kernel.insert_rows(
        "journal",
        [{"id": 7, "issuer_id": 1, "kind": "question", "body": "What survives? [p:1]",
          "created_at": "2026-11-01", "status": "open",
          "detail_json": json.dumps({"source": "red_team", "severity": "high", "lens": "one_factor",
                                     "title": "One <driver>", "attack": "Both fall together."})}],
    )  # fmt: skip
    kernel.insert_rows(
        "decisions",
        [{"issuer_id": 1, "decided_on": "2026-11-01", "action": "buy", "status": "needs_why",
          "size_usd": 12500.0, "created_at": "2026-11-01"},
        ],
    )  # fmt: skip
    kernel.insert_rows(
        "decisions",
        [{"issuer_id": 1, "decided_on": "2026-10-01", "action": "size", "status": "active",
          "target_weight_pct": 12.0, "notes": "Room <to> grow.", "created_at": "2026-10-01"}],
    )  # fmt: skip
    kernel.commit()
    kernel.close()
    page = _content(_get(base + "/c/ACME"))
    red = page[page.index("<section id='red-team'>") : page.index("<section id='commitments'>")]
    assert "href='/triage?t=ACME#alerts'>1 disclosure alert &rsaquo;</a>" in red
    assert "A quiet change." not in page
    row = red.split("<tr data-panel='panel-hub-challenge-7'>", 1)[1].split("</tr>", 1)[0]
    assert "k-pill-bad'>High" in row and "One &lt;driver&gt;" in row and "[p:1]" not in row
    assert "action='/redteam/7/respond'" in red and "value='/c/ACME#red-team'" in red
    calls = page[page.index("<section id='decisions'>") : page.index("<section id='red-team'>")]
    assert "Needs reason" in calls and "$12,500" in calls and "12.0% target" in calls
    assert "Room &lt;to&gt; grow." in calls and "href='/triage?t=ACME#fills'" in calls


def test_the_tools_are_closed_drawers_and_a_problem_is_never_in_one(base: str, db: Path) -> None:
    page = _content(_get(base + "/c/ACME"))
    tools = page[page.index("<section id='tools'>") :]
    labels = re.findall(r"<details class='qdrawer'><summary><span class='role-tag'>([^<]+)</span>"
                        r"<span>([^<]+)</span>", tools)  # fmt: skip
    assert ("Supporting data", "DCF workbench, editor &amp; Google Sheets sync") in labels
    assert ("Technical details", "Upload issuer document &amp; Ask") in labels
    assert "<details class='qdrawer' open>" not in tools and "Edit inputs" in tools
    kernel = KernelStore.open(db)
    kernel.begin()
    kernel.insert_rows(
        "runs",
        [_run(loop.DAILY, "ok", 0, results={"dcf": {"needs_review": {"ACME": "jumped 3x"}}})],
    )
    kernel.commit()
    kernel.close()
    page = _content(_get(base + "/c/ACME"))
    model = page[page.index("<section id='dcf'") :].split("<details", 1)[0]
    assert "needs your review" in model and "jumped 3x" in model


def test_a_watched_name_with_only_a_note_has_a_short_page(base: str, db: Path) -> None:
    page = _get(base + "/c/WCH")
    named = re.search(r"<nav class='secbar'[^>]*>(.*?)</nav>", page)
    assert named and re.findall(r"href='#([^']+)'", named[1]) == [
        "watch-note", "promote", "segments", "tools",
    ]  # fmt: skip
    body = _content(page)
    assert "Gross margin &lt;ramp&gt;" in body and "id='rules'" not in body
    form = body[body.index("action='/l/move'") :].split("</form>", 1)[0]
    assert re.findall(r"name='(\w+)' value='([^']*)'", form) == [
        ("ticker", "WCH"), ("from", "watchlist"), ("to", "evaluation"), ("next", "/c/WCH"),
    ]  # fmt: skip
    kernel = KernelStore.open(db)
    kernel.begin()
    kernel.insert_rows(
        "decisions",
        [{"issuer_id": 3, "decided_on": "2026-11-01", "action": "pass", "status": "active",
          "created_at": "2026-11-01"}],
    )  # fmt: skip
    kernel.commit()
    kernel.close()
    assert "id='rules'" in _get(base + "/c/WCH")  # a record on file brings the full page


# --- Explorer --------------------------------------------------------------------------------


def test_explorer_lists_what_is_on_file_by_the_owners_lists(base: str) -> None:
    page = _content(_get(base + "/explorer"))
    assert "Shared financials" not in page and "hared metrics" not in page
    order = [
        page.index(f"<h2>{name} (1)</h2>") for name in ("Portfolio", "Evaluation", "Watchlist")
    ]
    assert order == sorted(order) and "PEER" not in page
    held = _section(page, "Portfolio")
    assert "Acme &lt;Works&gt;" in held and "5Q revenue history" in held
    assert "Paid seats" in held and "Alpha revenue" in held and "Revenue guidance" in held
    assert "1 call · 1 document" in _words(held)  # an insider filing is no core document
    copied = html.unescape(re.findall(r"data-copy='([^']*)'", held)[0])
    assert "ACME (Acme <Works>)" in copied and "Paid seats, Alpha revenue" in copied
    assert "0Q revenue history" in _section(page, "Evaluation")
    watched = _section(page, "Watchlist")
    assert "0Q ingested · Watchlist" in watched and "Gross margin &lt;ramp&gt;" in watched
    assert "Copy thesis prompt" in watched and "$0" not in page and "k-pill-bad" not in page
    legend = _words(page[page.index("class='legend'") : page.index("class='find'")])
    assert "R Reported D Derived T Third-party M Guidance K Company KPI" in legend
    assert "<span class='role-tag'>Coverage note</span>" in page


def test_explorer_filters_by_list(base: str) -> None:
    page = _content(_get(base + "/explorer?list=watchlist"))
    assert "<h2>Watchlist (1)</h2>" in page and "<h2>Portfolio" not in page
    assert "aria-current='true' href='/explorer?list=watchlist'>Watchlist 1</a>" in page
    assert "<h2>Portfolio (1)</h2>" in _get(base + "/explorer?list=nonsense")


def test_search_finds_metrics_notes_and_exact_passages(base: str) -> None:
    page = _content(_get(base + "/explorer?q=gross+margin"))
    metrics = _section(page, "Matching company metrics")
    assert "60.00%" in metrics and "Q3 Sep 30, 2026" in metrics
    assert "<mark>Gross margin</mark>" in metrics and "Your note:" in metrics
    passages = _section(page, "Matching filing")
    assert "href='/s/p1'" in passages and "href='/s/p2'" in passages and "/s/p3" not in passages
    assert "We expect <mark>gross margin</mark> &lt;of&gt; 61% next year" in passages
    assert "Earnings call · Sep 30, 2026 · CFO" in passages and "Quarterly report" in passages
    copied = html.unescape(re.findall(r"data-copy='([^']*)'", passages)[0])
    assert copied.startswith('"') and "Counterread source /s/p" in copied
    assert "<h2>Evaluation" not in page  # BETA matches nothing, so it leaves the directory
    assert "<h2>Portfolio (1)</h2>" in page and "<h2>Watchlist (1)</h2>" in page


def test_search_reads_part_of_a_word_and_treats_the_term_as_text(base: str) -> None:
    page = _content(_get(base + "/explorer?q=ubscript"))
    assert "S<mark>ubscript</mark>ion" in page and "No whole-word match." in page
    for term in ('""', "%%", "a OR b*", "<script>x</script>", "''", "__"):
        page = _content(_get(f"{base}/explorer?{urllib.parse.urlencode({'q': term})}"))
        assert "<script>x" not in page and "Matching filing" in page
    assert "at least two characters" in _get(base + "/explorer?q=a")
    assert "No company you track matches." in _get(base + "/explorer?q=zzzz")


STORED_KEY = re.compile(r"\b(?:fin|calc|claim|kpi|segment|guidance):\S")


def _hits(page: str) -> dict[tuple[str, str], tuple[str, str]]:
    """(source, metric) -> the words of its row and the text its button copies."""
    out: dict[tuple[str, str], tuple[str, str]] = {}
    for row in _section(page, "Matching company metrics").split("<tr data-href=")[1:]:
        found = re.search(r"title='([^']+)'>\w</span><span>(.*?)</span></span>", row)
        if found:
            copied = html.unescape(row.split("data-copy='", 1)[1].split("'", 1)[0])
            out[(found[1], _words(found[2]))] = (_words(row), copied)
    return out


def test_guidance_is_shown_as_a_bound_and_never_as_a_result(base: str) -> None:
    page = _content(_get(base + "/explorer?q=revenue"))
    hits = _hits(page)
    for text in hits[("Reported", "Revenue")]:
        assert "1.20B USD" in text and "1.30B" not in text
    for text in hits[("Guidance", "Revenue")]:
        assert "at least 1.30B USD" in text and "for the quarter to Dec 31, 2026" in text
    assert hits[("Guidance", "Revenue")][1].startswith(
        "ACME (Acme <Works>): Revenue at least 1.30B"
    )
    held = _section(page, "Portfolio")
    assert f"{reader_style.source_tag('M')}Revenue guidance</span>" in held
    assert "Revenue guidance" in html.unescape(re.findall(r"data-copy='([^']*)'", held)[0])
    for shown in (
        page,
        _content(_get(base + "/explorer")),
        _content(_get(base + "/explorer?q=guidance")),
    ):
        assert not STORED_KEY.search(html.unescape(shown)) and "no figure in use" not in shown


def test_guidance_the_loop_extracts_is_the_guidance_shown(
    store: KernelStore, tmp_path: Path
) -> None:
    """The real writer, not a hand-made row, so its key, label and bounds cannot drift apart
    from the reader's. Metrics with a longer history do not push the guidance off the page."""
    told = "For the full year we expect revenue between $5.1 billion and $5.3 billion."
    store.begin()
    store.insert_rows(
        "passages",
        [{"id": 60, "document_id": 2, "kind": "transcript_turn", "locator_json": "{}",
          "speaker": "CFO", "text": told}],
    )  # fmt: skip
    lines = [f"fin:{name}_revenue" for name in ("cost_of", "deferred", "other")]
    store.ensure_metrics([{"key": k, "family": "financial", "label": k[4:]} for k in lines])
    store.insert_rows(
        "facts",
        [_fact(100 + 10 * n + i, 1, key, end, 1e8)
         for n, key in enumerate(lines) for i, end in enumerate(ENDS)],
    )  # fmt: skip
    store.commit()
    answer = [{"passage_id": 60, "quote": told, "metric": "fin:revenue", "comparator": "range",
               "low": 5.1e9, "high": 5.3e9, "unit": "USD", "span": "year",
               "target_period_end": "2027-06-30"}]  # fmt: skip
    done = commitments.extract(
        store, "ACME", "2026-09-30", lambda _: json.dumps(answer), model="test"
    )
    assert done["admitted"] == 1, done
    row, copied = _hits(reader_v4.explorer(store, tmp_path / "holdings", "revenue"))[
        ("Guidance", "Revenue")
    ]
    for text in (row, copied):
        assert "between 5.10B and 5.30B USD" in text and "for the year to Jun 30, 2027" in text


def test_a_bound_on_a_reported_quarter_is_a_kpi_and_not_guidance(base: str) -> None:
    hits = _hits(_content(_get(base + "/explorer?q=net+retention")))
    assert list(hits) == [("Company KPI", "Net retention")]
    for text in hits[("Company KPI", "Net retention")]:
        assert "over 121%" in text and "Q3 Sep 30, 2026" in text and "121.00%" not in text
        assert "bound or estimate" in text and "guidance" not in text.lower()
    held = _section(_content(_get(base + "/explorer")), "Portfolio")
    assert "Net retention" in held and "Net retention guidance" not in held


def test_the_company_page_words_its_commitments(base: str) -> None:
    said = _content(_get(base + "/c/ACME")).split("Management commitments (1)", 1)[1]
    row = _words(said.split("</table>", 1)[0])
    assert "Revenue at least 1.30B USD" in row and not STORED_KEY.search(row)


@pytest.mark.parametrize(
    ("comparator", "low", "high", "unit", "words"),
    [
        ("ge", 9e9, None, "USD", "at least 9.00B USD"),
        ("gt", 9e9, None, "USD", "more than 9.00B USD"),
        ("le", 40.0, None, "percent", "at most 40.00%"),
        ("lt", 1.2e6, None, "count", "less than 1.2M"),
        ("eq", 25.0, None, "bps", "about 25 bps"),
        ("range", 4.0, 5.0, "count", "between 4 and 5"),
        ("range", 4.0, 5.0, "percent", "between 4.00% and 5.00%"),
        ("None", 0.0, None, None, "no bound on file"),
    ],
)
def test_a_bound_is_said_in_words(
    comparator: str, low: float, high: float | None, unit: str | None, words: str
) -> None:
    claim = commitments.Claim(
        1, "fin:revenue", "2026-09-30", "2026-12-31", comparator, low, high, unit, "", None
    )
    assert reader_v4.said(claim) == words


@pytest.mark.parametrize(
    ("key", "label", "name"),
    [
        ("claim:fin:operating_income", "guidance: fin:operating_income", "Operating income"),
        ("claim:calc:revenue_yoy", "guidance: calc:revenue_yoy", "Revenue YOY"),
        ("claim:kpi:ACME:seats", "guidance: kpi:ACME:seats", "Paid seats"),
        ("claim:segment:revenue[product=Cloud]", "guidance: segment:revenue[product=Cloud]",
         "Cloud revenue"),
        ("calc:yoy:kpi:ACME:seats", "yoy:kpi:ACME:seats", "Paid seats growth"),
        ("calc:ratio:kpi:ACME:seats/fin:revenue", "ratio:kpi:ACME:seats/fin:revenue",
         "Paid seats as a share of revenue"),
        ("calc:sum_change_pp:kpi:ACME:ads_mix+kpi:ACME:aws_mix",
         "sum_change_pp:kpi:ACME:ads_mix+kpi:ACME:aws_mix",
         "Change in ads mix + AWS mix from a year earlier"),
        ("calc:trend_low:4:2:yoy@1:kpi:ACME:seats", "trend_low:4:2:yoy@1:kpi:ACME:seats",
         "Lowest projected paid seats growth"),
        ("ex_items:fin:operating_income", None, "Operating income excluding one-time items"),
        ("kpi:ACME:x", "Loans 90+ days: overdue", "Loans 90+ days: overdue"),
        ("kpi:ACME:crpo", "cRPO", "cRPO"),
    ],
)  # fmt: skip
def test_a_metric_name_never_holds_a_stored_key(key: str, label: str | None, name: str) -> None:
    said = reader_v4.metric_name(key, label, {"kpi:ACME:seats": "Paid seats"})
    assert said == name and not STORED_KEY.search(said)


def test_search_reads_past_accents_both_ways(store: KernelStore, tmp_path: Path) -> None:
    """The word index drops accents, so what checks its hits must drop them too."""
    store.begin()
    store.insert_rows(
        "documents",
        [{"id": 70 + n, "issuer_id": 1 + n, "kind": "ir_transcript", "period_end": f"{2020 + 6 * n}-12-31"}
         for n in (0, 1)],
    )  # fmt: skip
    texts = ("We compete with Itaú and Itaú <Unibanco>.", "Itau is a peer.")
    apart = "Itau\N{COMBINING ACUTE ACCENT}"  # the accent is a character of its own
    assert apart in texts[0]
    store.insert_rows(  # newer calls of ACME, so only the index reaches the old one
        "documents",
        [{"id": 75 + n, "issuer_id": 1, "kind": "ir_transcript", "period_end": "2026-12-31"}
         for n in range(reader_v4.SCAN_DOCUMENTS)],
    )  # fmt: skip
    store.insert_rows(
        "passages",
        [{"id": 70 + n, "document_id": 70 + n, "kind": "turn", "locator_json": "{}", "text": text}
         for n, text in enumerate(texts)],
    )  # fmt: skip
    for n in (0, 1):
        store.index_passages(70 + n)
    store.add_to_list("watchlist", "ITUB", added_at="2026-11-01", note="Itaú, the São Paulo bank")
    store.commit()
    for term in ("Itau", "itaú", "ITAÚ"):
        page = reader_v4.explorer(store, tmp_path / "holdings", term)
        passages = _section(page, "Matching filing")
        assert re.findall(r"class='sub' href='/s/(p\d+)'", passages) == ["p71", "p70"], term
        assert "<mark>Itaú</mark> and <mark>Itaú</mark> &lt;Unibanco&gt;" in passages
        assert "Your note: <mark>Itaú</mark>, the São Paulo bank" in page
    assert "<mark>São Paulo</mark>" in reader_v4.explorer(store, tmp_path / "holdings", "sao paulo")


def test_part_of_a_word_is_found_in_a_carried_document(store: KernelStore, tmp_path: Path) -> None:
    store.begin()
    store.insert_rows(
        "documents",
        [{"id": 80, "issuer_id": 2, "kind": "legacy:ir_transcript", "period_end": "2026-06-30"}],
    )
    store.insert_rows(
        "passages",
        [{"id": 80, "document_id": 80, "kind": "turn", "locator_json": "{}",
          "text": "Interchange fees rose."}],
    )  # fmt: skip
    store.index_passages(80)
    store.commit()
    page = reader_v4.explorer(store, tmp_path / "holdings", "terchang")
    assert "In<mark>terchang</mark>e fees" in page and "Earnings call · Jun 30, 2026" in page


def test_a_passage_of_an_annual_exhibit_names_its_document(
    store: KernelStore, tmp_path: Path
) -> None:
    store.begin()
    store.insert_rows(
        "documents",
        [{"id": 81, "issuer_id": 2, "kind": "sec_annual_exhibit", "period_end": "2025-12-31"}],
    )
    store.insert_rows(
        "passages",
        [{"id": 81, "document_id": 81, "kind": "section", "locator_json": "{}",
          "text": "The streaming agreement covers all gold."}],
    )  # fmt: skip
    store.index_passages(81)
    store.commit()
    page = reader_v4.explorer(store, tmp_path / "holdings", "streaming agreement")
    assert "Annual report exhibit · Dec 31, 2025" in page and "Sec annual exhibit" not in page


def _part_words(store: KernelStore, text: str) -> None:
    """``text`` twice in the newest call of each of five companies: more than a page of hits."""
    store.begin()
    for n in range(5):
        store.add_to_list("evaluation", f"NEW{n}", added_at="2026-11-01")
        store.insert_rows(
            "documents",
            [{"id": 90 + n, "issuer_id": store.issuer_id(f"NEW{n}"), "kind": "ir_transcript",
              "period_end": "2026-12-31"}],
        )  # fmt: skip
        store.insert_rows(
            "passages",
            [{"id": 900 + 2 * n + i, "document_id": 90 + n, "kind": "turn", "locator_json": "{}",
              "text": text} for i in (0, 1)],
        )  # fmt: skip
        store.index_passages(90 + n)
    store.commit()


@pytest.mark.parametrize(
    ("term", "newer", "older", "shown"),
    [
        ("RPO", "The corporate purpose holds.", "Our corporate RPO grew.",
         "Our corporate <mark>RPO</mark> grew."),
        ("ai", "We maintain our aim.", "We maintain AI spend.", "We maintain <mark>AI</mark> spend."),
        ("ARR", "The warrant is out.", "A warrant, not ARR.", "A warrant, not <mark>ARR</mark>."),
        ("NIM", "The minimum holds.", "At a minimum, NIM rose.",
         "At a minimum, <mark>NIM</mark> rose."),
    ],
)  # fmt: skip
def test_part_of_a_word_never_hides_the_word_itself(
    store: KernelStore, tmp_path: Path, term: str, newer: str, older: str, shown: str
) -> None:
    _part_words(store, newer)
    store.begin()
    store.insert_rows(  # behind the newest documents of NEW0, so only the index reaches it
        "documents",
        [{"id": 95 + n, "issuer_id": store.issuer_id("NEW0"), "kind": "ir_transcript",
          "period_end": end} for n, end in enumerate(("2024-12-31", *ENDS[-2:]))],
    )  # fmt: skip
    store.insert_rows(
        "passages",
        [{"id": 950, "document_id": 95, "kind": "turn", "locator_json": "{}", "text": older}],
    )
    store.index_passages(95)
    store.commit()
    recent = store.documents(issuer_id=store.issuer_id("NEW0") or 0)[: reader_v4.SCAN_DOCUMENTS]
    assert 95 not in {int(row["id"]) for row in recent}
    page = reader_v4.explorer(store, tmp_path / "holdings", term)
    passages = _section(page, "Matching filing")
    assert re.findall(r"class='sub' href='/s/(p\d+)'", passages) == ["p950"]
    assert shown in passages and newer not in _words(passages)
    assert "No whole-word match" not in passages


def test_part_of_a_word_is_shown_with_a_notice_when_no_whole_word_exists(
    store: KernelStore, tmp_path: Path
) -> None:
    _part_words(store, "The corporate purpose holds.")
    page = reader_v4.explorer(store, tmp_path / "holdings", "RPO")
    passages = _section(page, "Matching filing")
    assert passages.count("The co<mark>rpo</mark>rate pu<mark>rpo</mark>se holds.") == 8
    assert "No whole-word match. Read the newest 3 documents of each company." in passages


@pytest.mark.parametrize("term", ["NU", "nu"])
def test_a_ticker_finds_its_company_alone(store: KernelStore, tmp_path: Path, term: str) -> None:
    """``nu`` is in every ``revenue``, and another company can name Nu."""
    store.begin()
    store.add_to_list("evaluation", "NU", added_at="2026-11-01", note="Cheap deposits")
    issuer = store.issuer_id("NU")
    assert issuer is not None
    store.ensure_metrics(
        [{"key": "kpi:NU:customers", "family": "kpi", "label": "Customers", "issuer_id": issuer}]
    )
    store.insert_rows(
        "documents",
        [{"id": 90, "issuer_id": issuer, "kind": "ir_transcript", "period_end": "2026-09-30"}],
    )
    store.insert_rows(
        "passages",
        [{"id": 900 + n, "document_id": document, "kind": "turn", "locator_json": "{}", "text": text}
         for n, (document, text) in enumerate(((90, "Nu grew."), (2, "Nu is a peer.")))],
    )  # fmt: skip
    for document, after in ((90, 0), (2, 900)):
        store.index_passages(document, after=after)
    store.insert_rows(
        "facts",
        [_fact(300, issuer, "fin:revenue", ENDS[-1], 4e9),
         _fact(301, issuer, "kpi:NU:customers", ENDS[-1], 1.27e8, unit="count", currency=None)],
    )  # fmt: skip
    store.commit()
    page = reader_v4.explorer(store, tmp_path / "holdings", term)
    assert "<h2>Evaluation (1)</h2>" in page
    assert "<h2>Portfolio" not in page and "<h2>Watchlist" not in page
    assert set(re.findall(r"<tr data-href='([^']+)'", page)) == {"/c/NU"}
    metrics = _section(page, "Matching company metrics")
    assert list(_hits(page)) == [("Company KPI", "Customers"), ("Reported", "Revenue")]
    assert "127.0M" in metrics and "4.00B USD" in metrics and "1.20B" not in metrics
    assert "Your note: Cheap deposits" in metrics and "<mark>" not in metrics
    passages = _section(page, "Matching filing")
    assert re.findall(r"class='sub' href='/s/(p\d+)'", passages) == ["p900"]
    assert "<mark>Nu</mark> grew." in passages


def _on_file(store: KernelStore, ticker: str, metrics: dict[str, tuple[str, int]]) -> None:
    """An evaluation company with ``metrics``: key -> its label and how many quarters."""
    store.begin()
    store.add_to_list("evaluation", ticker, added_at="2026-11-01")
    issuer = store.issuer_id(ticker)
    assert issuer is not None
    store.ensure_metrics(
        [{"key": key, "family": "kpi" if key.startswith("kpi:") else "financial", "label": label,
          "issuer_id": issuer if key.startswith("kpi:") else None}
         for key, (label, _) in metrics.items()]
    )  # fmt: skip
    store.insert_rows(
        "facts",
        [_fact(1000 * issuer + 10 * n + i, issuer, key, end, 1e9)
         for n, (key, (_, periods)) in enumerate(metrics.items())
         for i, end in enumerate(ENDS[-periods:])],
    )  # fmt: skip
    store.commit()


def _listed(page: str) -> set[str]:
    """The companies in the directory, under the two result panels."""
    return set(re.findall(r"<td><a class='name' href='/c/([^']+)'", page))


AI_INSIDE = {
    "fin:retained_earnings": ("Retained earnings", 5),
    "fin:apic": ("Additional paid-in capital", 5),
    "fin:taxes_paid": ("Income taxes paid", 5),
    "fin:interest_paid": ("Interest paid", 5),
}


@pytest.mark.parametrize("term", ["AI", "ai"])
def test_a_metric_that_holds_the_word_is_not_hidden_by_parts_of_words(
    store: KernelStore, tmp_path: Path, term: str
) -> None:
    """``ai`` is in the longer histories, which took the three places of the company."""
    _on_file(store, "AVGO", AI_INSIDE | {"kpi:AVGO:ai_growth": ("AI semiconductor revenue YoY", 2)})
    _on_file(store, "BANK", {"fin:retained_earnings": ("Retained earnings", 5)})
    _part_words(store, "We maintain our aim.")  # parts of words in passages list nobody either
    page = reader_v4.explorer(store, tmp_path / "holdings", term)
    metrics = _section(page, "Matching company metrics")
    assert list(_hits(page)) == [("Company KPI", "AI semiconductor revenue YOY")]
    assert "<mark>AI</mark> semiconductor" in metrics and "1 of 1" in metrics
    assert "Retained" not in metrics and "Interest paid" not in metrics
    assert "No whole-word match" not in metrics
    assert _listed(page) == {"AVGO"}


def test_part_of_a_metric_name_is_shown_with_a_notice_when_no_whole_word_exists(
    store: KernelStore, tmp_path: Path
) -> None:
    _on_file(store, "BANK", AI_INSIDE)
    page = reader_v4.explorer(store, tmp_path / "holdings", "etain")
    metrics = _section(page, "Matching company metrics")
    assert "R<mark>etain</mark>ed earnings" in metrics
    assert "No whole-word match. 1 of 1" in metrics and _listed(page) == {"BANK"}


def test_a_note_that_holds_the_word_puts_parts_of_words_aside(
    store: KernelStore, tmp_path: Path
) -> None:
    _on_file(store, "BANK", AI_INSIDE)
    store.begin()
    store.add_to_list("watchlist", "NOTE", added_at="2026-11-01", note="Main AI supplier")
    store.add_to_list("watchlist", "MISS", added_at="2026-11-01", note="Waiting for a fair price")
    store.commit()
    page = reader_v4.explorer(store, tmp_path / "holdings", "AI")
    metrics = _section(page, "Matching company metrics")
    assert "Your note: Main <mark>AI</mark> supplier" in metrics and "1 of 1" in metrics
    assert _listed(page) == {"NOTE"}


@pytest.mark.parametrize("term", ["fin", "calc", "kpi", "claim", "fin:revenue"])
def test_a_stored_key_is_not_searched(base: str, term: str) -> None:
    page = _content(_get(f"{base}/explorer?{urllib.parse.urlencode({'q': term})}"))
    assert "No metric or note matches." in page and not _hits(page)


def test_a_capital_after_a_small_letter_starts_a_word(store: KernelStore, tmp_path: Path) -> None:
    """``RPO`` finds ``cRPO``, also beside a plain ``RPO``, and never ``Corporate``."""
    _on_file(store, "CRM", {"kpi:CRM:crpo": ("cRPO", 2)})
    _on_file(store, "BANK", {"fin:costs": ("Corporate costs", 5)})
    page = reader_v4.explorer(store, tmp_path / "holdings", "RPO")
    assert "c<mark>RPO</mark>" in page and _listed(page) == {"CRM"}
    _on_file(store, "NOW", {"kpi:NOW:rpo": ("RPO", 2)})
    page = reader_v4.explorer(store, tmp_path / "holdings", "rpo")
    metrics = _section(page, "Matching company metrics")
    assert "c<mark>RPO</mark>" in metrics and "<span><mark>RPO</mark>" in metrics
    assert "No whole-word match" not in metrics and _listed(page) == {"CRM", "NOW"}


@pytest.mark.parametrize("term", ["customer", "customers", "Customers"])
def test_a_plural_and_its_singular_find_each_other(
    store: KernelStore, tmp_path: Path, term: str
) -> None:
    """A whole ``Customer`` at one company does not hide ``Customers`` at another."""
    _on_file(store, "PYPL", {"kpi:PYPL:per": ("Net Revenue per Active Customer", 2)})
    _on_file(store, "NOW", {"kpi:NOW:acv": ("Customers above $5M ACV growth", 2)})
    page = reader_v4.explorer(store, tmp_path / "holdings", term)
    metrics = _section(page, "Matching company metrics")
    assert set(_hits(page)) == {
        ("Company KPI", "Net Revenue per Active Customer"),
        ("Company KPI", "Customers above $5M ACV growth"),
    }
    assert "Active <mark>Customer</mark></span>" in metrics
    assert "<mark>Customers</mark> above" in metrics
    assert "No whole-word match" not in metrics and _listed(page) == {"PYPL", "NOW"}


@pytest.mark.parametrize(
    ("terms", "one", "more"),
    [
        (("tax", "taxes", "Tax"), "Income tax expense", "Income taxes paid"),
        (("fee", "fees", "Fees"), "Take rate per fee", "Service fees"),
    ],
)
def test_a_three_letter_word_and_its_plural_find_each_other(
    store: KernelStore, tmp_path: Path, terms: tuple[str, ...], one: str, more: str
) -> None:
    _on_file(store, "PYPL", {"kpi:PYPL:one": (one, 2)})
    _on_file(store, "NOW", {"kpi:NOW:more": (more, 2)})
    for term in terms:
        page = reader_v4.explorer(store, tmp_path / "holdings", term)
        assert set(_hits(page)) == {("Company KPI", one), ("Company KPI", more)}, term
        assert _listed(page) == {"PYPL", "NOW"}, term
        assert "No whole-word match" not in _section(page, "Matching company metrics")


@pytest.mark.parametrize("term", ["deposit", "deposits", "Depósit"])
def test_a_passage_with_the_plural_is_found_beside_the_singular(
    store: KernelStore, tmp_path: Path, term: str
) -> None:
    """In the newest documents, which are read, and in an older one, which only the index finds."""
    _on_file(store, "BANK", {"kpi:BANK:deposits": ("Deposits", 2)})
    _on_file(store, "PEER", {"fin:revenue": ("Revenue", 2)})
    bank, peer = store.issuer_id("BANK"), store.issuer_id("PEER")
    store.begin()
    store.insert_rows(
        "documents",
        [{"id": 90 + n, "issuer_id": issuer, "kind": "ir_transcript", "period_end": end}
         for n, (issuer, end) in enumerate(
             ((bank, "2026-12-31"), (peer, "2020-12-31"), *[(peer, "2026-12-31")] * 3))],
    )  # fmt: skip
    texts = ((90, "One deposit product."), (90, "Our deposits <all> grew."),
             (91, "Brokered deposits fell."), (91, "The depositary bank."))  # fmt: skip
    store.insert_rows(
        "passages",
        [{"id": 900 + n, "document_id": document, "kind": "turn", "locator_json": "{}", "text": text}
         for n, (document, text) in enumerate(texts)],
    )  # fmt: skip
    store.index_passages(90)
    store.index_passages(91)
    store.commit()
    page = reader_v4.explorer(store, tmp_path / "holdings", term)
    passages = _section(page, "Matching filing")
    assert re.findall(r"class='sub' href='/s/(p\d+)'", passages) == ["p900", "p901", "p902"]
    assert "One <mark>deposit</mark> product." in passages
    assert "Our <mark>deposits</mark> &lt;all&gt; grew." in passages
    assert "Brokered <mark>deposits</mark> fell." in passages
    assert "No whole-word match" not in passages and "as typed" not in passages
    assert "<mark>Deposits</mark>" in _section(page, "Matching company metrics")
    assert _listed(page) == {"BANK", "PEER"}


@pytest.mark.parametrize("term", ['deposit" OR "x', "deposit*", "text:deposit", "NEAR(deposit"])
def test_search_text_is_never_read_as_index_syntax(
    store: KernelStore, tmp_path: Path, term: str
) -> None:
    assert "Matching filing" in reader_v4.explorer(store, tmp_path / "holdings", term)


def test_a_phrase_says_that_older_documents_match_it_as_typed(base: str) -> None:
    passages = _section(_content(_get(base + "/explorer?q=gross+margins")), "Matching filing")
    assert "<mark>gross margin</mark>" in passages  # the newest documents are read in each form
    assert "Older documents match a phrase as typed" in passages


def test_a_note_and_a_phrase_match_in_the_plural(store: KernelStore, tmp_path: Path) -> None:
    store.begin()
    store.add_to_list(
        "watchlist", "NOTE", added_at="2026-11-01", note="Watch gross margins, then buy"
    )
    store.commit()
    metrics = _section(
        reader_v4.explorer(store, tmp_path / "holdings", "gross margin"), "Matching company metrics"
    )
    assert "<mark>Gross margin</mark>" in metrics
    assert "Your note: Watch <mark>gross margins</mark>, then buy" in metrics


def test_the_words_as_typed_come_before_a_plural(store: KernelStore, tmp_path: Path) -> None:
    """Longer histories of the plural do not take the three places of the company."""
    plural = {f"kpi:NOW:c{n}": (f"Customers in region {n}", 5) for n in range(3)}
    _on_file(store, "NOW", plural | {"kpi:NOW:churn": ("Customer churn", 1)})
    page = reader_v4.explorer(store, tmp_path / "holdings", "customer")
    assert next(iter(_hits(page))) == ("Company KPI", "Customer churn")
    assert "3 of 4" in _section(page, "Matching company metrics")


@pytest.mark.parametrize(
    ("one", "more"),
    [
        ("customer", "customers"),
        ("margin", "margins"),
        ("seat", "seats"),
        ("revenue", "revenues"),
        ("expense", "expenses"),
        ("business", "businesses"),
        ("branch", "branches"),
        ("subsidiary", "subsidiaries"),
        ("survey", "surveys"),
        ("tax", "taxes"),
        ("fee", "fees"),
        ("DAU", "DAUs"),
        ("KPI", "KPIs"),
        ("ARR", "ARRs"),
    ],
)
def test_a_word_is_read_in_its_plural_and_singular(one: str, more: str) -> None:
    for typed, text in ((one, more), (more, one), (one, one), (more, more)):
        found = reader_v4._pattern(  # pyright: ignore[reportPrivateUsage]
            typed, whole_word=True
        )
        assert found.fullmatch(text), (typed, text)
        assert not found.search(f"{text}x") and not found.search(f"X{text}")


@pytest.mark.parametrize(
    ("typed", "text"),
    [
        ("AI", "AIs"),
        ("NU", "nus"),
        ("gas", "GA expense"),
        ("EPS", "EP"),
        ("RPO", "Corporate purpose"),
        ("ROAS", "ROA"),
        ("ROA", "ROAS"),
        ("news", "New products"),
        ("new", "News revenue"),
        ("earnings", "Interest-earning assets"),
        ("sales", "Securities available for sale"),
        ("business", "busines"),
    ],
)
def test_an_acronym_or_another_word_is_no_plural(typed: str, text: str) -> None:
    found = reader_v4._pattern(  # pyright: ignore[reportPrivateUsage]
        typed, whole_word=True
    )
    assert not found.search(text)


def test_a_company_name_is_found_from_the_start_of_a_word(
    store: KernelStore, tmp_path: Path
) -> None:
    root = tmp_path / "holdings"
    for ticker, name in (("FFH", "Fairfax"), ("ABCD", "Works Council")):
        document = json.dumps({"ticker": ticker, "name": name})
        (root / f"{ticker}.json").write_text(document, encoding="utf-8")
        _on_file(store, ticker, {"fin:revenue": ("revenue", 1)})
    assert _listed(reader_v4.explorer(store, root, "wor")) == {"ACME", "ABCD"}
    assert _listed(reader_v4.explorer(store, root, "airf")) == {"FFH"}  # no better match


@pytest.mark.parametrize("only", ["Watchlist", "Evaluation"])
@pytest.mark.parametrize("term", ["NU", "nu"])
def test_a_ticker_on_another_list_is_pointed_to_and_not_searched_as_text(
    store: KernelStore, tmp_path: Path, only: str, term: str
) -> None:
    _on_file(store, "BANK", {"fin:revenue": ("revenue", 5)})
    store.begin()
    store.insert_rows("issuers", [{"id": 60, "ticker": "NU", "list_type": "portfolio"}])
    store.add_to_list("watchlist", "NOTE", added_at="2026-11-01", note="Buy when revenue turns")
    store.commit()
    page = reader_v4.explorer(store, tmp_path / "holdings", term, only.lower())
    assert f"NU is in Portfolio, not {only}." in page
    notice = page.split(f"not {only}.", 1)[1].split("</p>", 1)[0]
    links = [html.unescape(href) for href in re.findall(r"href='([^']+)'", notice)]
    assert links == ["/explorer?list=portfolio&q=NU"]
    assert "Revenue" not in page and "Your note:" not in page and "<tr data-href" not in page
    assert "Matching" not in page and "No company you track matches." not in page
    for there in ("portfolio", ""):  # its own list, and all lists
        page = reader_v4.explorer(store, tmp_path / "holdings", term, there)
        assert _listed(page) == {"NU"} and "NU is in" not in page


def test_a_common_word_is_answered_without_the_index(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The index joins every passage that holds the word, once a company: 4 s of a search for
    "revenue" on a large file. Eight hits in the newest documents make it unnecessary."""
    store.begin()
    for n in range(4):
        store.add_to_list("evaluation", f"NEW{n}", added_at="2026-11-01")
        issuer = store.issuer_id(f"NEW{n}")
        store.insert_rows(
            "documents",
            [{"id": 90 + 2 * n + d, "issuer_id": issuer, "kind": "ir_transcript",
              "period_end": ("2026-09-30", "2026-12-31")[d]} for d in (0, 1)],
        )  # fmt: skip
        store.insert_rows(
            "passages",
            [{"id": 900 + 10 * n + i, "document_id": 90 + 2 * n + i // 3, "kind": "turn",
              "locator_json": "{}", "text": "Churn fell."} for i in range(6)],
        )  # fmt: skip
    store.commit()

    def refused(*_a: object, **_k: object) -> list[Any]:
        raise AssertionError("the index was read")

    monkeypatch.setattr(store, "search_issuer_passages", refused)
    passages = _section(
        reader_v4.explorer(store, tmp_path / "holdings", "churn"), "Matching filing"
    )
    found = re.findall(r"href='/s/p(\d+)'>Earnings call · (\w+)", passages)
    assert len(found) == reader_v4.PASSAGE_HITS and {month for _, month in found} == {"Dec"}


def test_a_company_is_counted_again_only_when_the_database_changes(
    db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read: list[int] = []
    real = KernelStore.admitted_facts

    def counted(self: KernelStore, issuer_id: int, keys: Any) -> Any:
        read.append(issuer_id)
        return real(self, issuer_id, keys)

    monkeypatch.setattr(KernelStore, "admitted_facts", counted)

    def view() -> str:  # each request opens the file for itself
        kernel = KernelStore.open(db)
        try:
            return reader_v4.explorer(kernel, tmp_path / "holdings")
        finally:
            kernel.close()

    assert "5Q revenue history" in view() and read
    read.clear()
    assert "5Q revenue history" in view() and not read
    writer = KernelStore.open(db)
    writer.begin()
    writer.insert_one("facts", _fact(200, 1, "fin:revenue", "2025-06-30", 7e8))
    assert "5Q revenue history" in view()  # not committed yet
    writer.commit()
    assert "6Q revenue history" in view()  # seen while the writer still holds the file open
    writer.close()
    assert "6Q revenue history" in view()


def test_a_reported_and_a_derived_figure_of_one_metric_stay_apart(
    store: KernelStore, tmp_path: Path
) -> None:
    """After an annual report Q3 is reported and Q4 is derived: neither letter shows the other's."""
    q4 = {"kind": "derived", "formula_id": "quarter_from_ytd@1", "document_id": None}
    store.begin()
    store.insert_one("facts", _fact(40, 1, "fin:revenue", "2026-12-31", 1.5e9, **q4))
    store.insert_one("facts", _fact(41, 1, "calc:gross_margin", ENDS[-2], 58.0, unit="percent"))
    store.commit()

    def rows(term: str) -> dict[str, tuple[str, str]]:
        page = reader_v4.explorer(store, tmp_path / "holdings", term)
        found = _section(page, "Matching company metrics").split("<tr data-href='/c/ACME'>")[1:]
        shown = {re.search(r"title='([^']+)'", row): row for row in found}
        return {
            tag[1]: (_words(row), html.unescape(row.split("data-copy='", 1)[1].split("'", 1)[0]))
            for tag, row in shown.items()
            if tag
        }

    revenue = rows("revenue")
    for letter, own, other in (("Reported", "1.20B", "1.50B"), ("Derived", "1.50B", "1.20B")):
        for text in revenue[letter]:
            assert own in text and other not in text, (letter, text)
        assert f"; {letter.lower()})" in revenue[letter][1]
    assert "Q3 Sep 30, 2026" in revenue["Reported"][0]
    assert "Q4 Dec 31, 2026" in revenue["Derived"][0]
    margin = rows("gross margin")  # the other way round: the reported figure is the older one
    assert "58.00%" in margin["Reported"][0] and "60.00%" in margin["Derived"][0]


@pytest.mark.parametrize(
    ("unit", "currency", "after"),
    [
        ("bps", "USD", " bps"),
        ("bps", "TWD", " bps"),
        ("pp", "USD", " pp"),
        ("percent", "TWD", ""),
        ("ratio", "USD", ""),
        ("USD", "USD", " USD"),
        ("actual", "USD", " USD"),
        ("count", None, ""),
    ],
)
def test_only_an_amount_is_followed_by_its_currency(
    unit: str, currency: str | None, after: str
) -> None:
    measure = reader_v4._measure  # pyright: ignore[reportPrivateUsage]
    assert measure(unit, currency) == after


def test_a_margin_change_is_never_shown_as_money(store: KernelStore, tmp_path: Path) -> None:
    """A derived proportion keeps the currency behind it: the page and its Copy text give the
    figure's own unit."""
    store.begin()
    for ident, key, value, unit in (
        (50, "calc:change_bps:calc:gross_margin", -90.0, "bps"),
        (51, "calc:yoy_pp:calc:gross_margin", -0.9, "pp"),
    ):
        store.ensure_metrics([{"key": key, "family": "financial", "label": key.partition(":")[2]}])
        store.insert_one("facts", _fact(ident, 1, key, ENDS[-1], value, unit=unit, kind="derived"))
    store.commit()
    page = _section(
        reader_v4.explorer(store, tmp_path / "holdings", "gross margin"),
        "Matching company metrics",
    )
    copied = html.unescape(" ".join(re.findall(r"data-copy='([^']*)'", page)))
    for text in (_words(page), copied):
        assert "-90 bps" in text and "-0.9 pp" in text
        assert "-90 USD" not in text and "-0.9 USD" not in text


def test_a_phrase_is_found_behind_newer_passages_with_the_words_apart(
    store: KernelStore, tmp_path: Path
) -> None:
    """BETA has a hit, so the scan that runs when nobody has one cannot hide a loss at ACME."""
    store.begin()
    store.insert_rows(
        "documents",
        [{"id": 50 + n, "issuer_id": n, "kind": "ir_transcript", "period_end": "2026-12-31"}
         for n in (1, 2)],
    )  # fmt: skip
    store.insert_rows(
        "passages",
        [{"id": 50 + n, "document_id": 51 if n else 52, "kind": "turn", "locator_json": "{}",
          "speaker": "CEO", "text": f"Gross profit grew and the operating margin held, point {n}."
          if n else "Our gross margin is 40%."} for n in range(9)],
    )  # fmt: skip
    store.index_passages(51)
    store.index_passages(52)
    store.commit()
    page = reader_v4.explorer(store, tmp_path / "holdings", "gross margin")
    passages = _section(page, "Matching filing")
    assert re.findall(r"class='sub' href='/s/(p\d+)'", passages) == ["p50", "p1", "p2"]
    assert "No whole-word match." not in passages


# --- Library ---------------------------------------------------------------------------------


def test_library_links_the_latest_of_each_report(base: str) -> None:
    page = _content(_get(base + "/library"))
    assert "Next." not in page and "Old." not in page and "<details" not in page
    row = page.split("data-href='/c/ACME'", 1)[1].split("</tr>", 1)[0]
    assert re.findall(r"href='(/r/\d+)'", row) == ["/r/4", "/r/3", "/r/1"]
    assert "Copy kernel dcf push" in row and "dcf push --ticker ACME" in row
    beta = page.split("data-href='/c/BETA'", 1)[1].split("</tr>", 1)[0]
    assert beta.count("None yet") == 4 and "WCH" not in page
    assert page.count("aria-sort='none'") == 7 and "data-sort" in page


def test_library_links_the_sheet_when_one_is_stored(db: Path, base: str) -> None:
    kernel = KernelStore.open(db)
    kernel.begin()
    kernel.insert_rows("runs", [_run("dcf_sheet:ACME", "ok", 0, sheet_id="sheet-1", from_run="")])
    kernel.commit()
    kernel.close()
    page = _content(_get(base + "/library"))
    assert "href='https://docs.google.com/spreadsheets/d/sheet-1/edit'" in page
    assert "Sheet behind" in page and "Copy kernel dcf push" not in page


# --- Trust -----------------------------------------------------------------------------------


def test_trust_sorts_issues_into_four_plain_buckets(store: KernelStore, tmp_path: Path) -> None:
    store.begin()
    store.insert_rows(
        "artifacts",
        [{"issuer_id": 1, "kind": "post_earnings_readout", "period_end": "2026-09-27",
          "body_md": "x", "citations_json": "{}", "input_sha256": "z", "verification": "v",
          "created_at": "2026-10-01"}],
    )  # fmt: skip
    store.insert_rows(
        "decisions",
        [{"issuer_id": 1, "decided_on": "2026-11-01", "action": "buy", "status": "needs_why",
          "created_at": "2026-11-01"}],
    )  # fmt: skip
    store.insert_rows(
        "alerts",
        [{"issuer_id": 1, "kind": "disclosure:item_removed", "body": "x", "created_at": "2026-11-01",
          "resolved_at": _stamp(days)} for days in (2, 90)],
    )  # fmt: skip
    store.commit()
    root = tmp_path / "holdings"
    page = _content(reader.trust_page(store, root))
    strip = _words(page[page.index("<dl class='strip'>") : page.index("</dl>")])
    for bucket in ("Data error", "Model / mapping gap", "Source limit", "Waiting on you"):
        assert bucket in strip
    assert "Resolved 1 Closed in the last 30 days" in strip
    waiting = {"trades": 1, "challenges": 0, "alerts": 0}
    found = {i.title: i for i in reader_v4.issues(store, root, waiting)}
    assert found["The same quarter's report is saved under two dates"].bucket == reader_v4.DATA
    assert found["2 tracked companies show no name"].scope == "BETA, WCH"
    assert found["1 readout did not pass the fact check"].bucket == reader_v4.MODEL
    assert found["1 DCF model is not up to date in Google Sheets"].bucket == reader_v4.MODEL
    assert found["No DCF model for 1 company"].scope == "BETA"
    assert found["1 trade has no written reason"].bucket == reader_v4.OWNER
    table = page.split("<h2>Open issues", 1)[1].split("<template", 1)[0]
    assert "BUG-" not in page and "uncited_figure" not in table and "dcf push" not in table
    drawer = page.split("Each issue", 1)[0].split("class='role-tag'>Technical details", 1)[1]
    assert "<code>" in drawer
    assert table.count("<tr data-panel=") == len(found) == page.count("<template id='panel-issue-")
    assert "<details" not in table  # an open issue is never folded


def test_a_stored_name_stands_in_for_a_missing_thesis_file(base: str, db: Path) -> None:
    """SEC, Portfolio Tracker and market quotes fill ``issuers.name``; the thesis file is first."""
    kernel = KernelStore.open(db)
    assert kernel.set_issuer_name(2, "Beta Systems") and kernel.set_issuer_name(1, "ACME INC")
    assert kernel.issuer_names() == {1: "ACME INC", 2: "Beta Systems"}
    kernel.close()
    trust = _content(_get(base + "/trust"))
    issue = trust.split("1 tracked company shows no name", 1)[1].split("</tr>", 1)[0]
    assert "WCH" in issue and "BETA" not in issue
    assert "SEC, Portfolio Tracker or market data" in trust
    page = _get(base + "/explorer")
    assert "data-search-aliases='Evaluation'>BETA · Beta Systems</option>" in page
    assert "data-search-aliases='Portfolio'>ACME · Acme &lt;Works&gt;</option>" in page
    assert "ACME INC" not in page
    assert "Beta Systems" in _section(_content(page), "Evaluation")
    assert "on BETA (Beta Systems)" in page  # the copied prompt
    for path in ("/library", "/explorer?q=Beta", "/explorer?q=systems"):
        shown = _content(_get(base + path))
        assert "<div class='sub'>Beta Systems</div>" in shown, path
    assert _listed(shown) == {"BETA"}
    kernel = KernelStore.open(db)
    kernel.set_issuer_name(3, "Watched Co")
    kernel.close()
    trust = _content(_get(base + "/trust"))
    assert "no name" not in trust


def test_a_source_that_did_not_answer_is_a_source_limit(store: KernelStore, tmp_path: Path) -> None:
    store.begin()
    store.insert_rows("runs", [_run("roster", "failed", 0)])
    store.commit()
    found = {i.title: i for i in reader_v4.issues(store, tmp_path / "holdings", {})}
    assert found["Portfolio Tracker did not answer"].bucket == reader_v4.SOURCE


def test_one_unreadable_thesis_file_stops_no_page_that_does_not_need_it(
    base: str, tmp_path: Path
) -> None:
    for bad in ('{"name": "Acme', '["not", "an", "object"]'):
        (tmp_path / "holdings" / "ACME.json").write_text(bad, encoding="utf-8")
        for path in ("/s/f1", "/review", "/triage", "/a", "/p", "/r/1", "/library", "/explorer",
                     "/trust", "/c/BETA"):  # fmt: skip
            assert "<option value='ACME' data-search-aliases='Portfolio'>ACME</option>" in _get(
                base + path
            ), path
        trust = _content(_get(base + "/trust"))
        assert "1 thesis file cannot be read" in trust
        assert "2 tracked companies show no name" in trust  # BETA and WCH, not ACME


def test_a_thesis_file_is_read_once_until_it_changes(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, read = tmp_path / "holdings", list[str]()
    real = thesis.get

    def counted(ticker: str, where: Path) -> thesis.Thesis | None:
        read.append(ticker)
        return real(ticker, where)

    monkeypatch.setattr(thesis, "get", counted)
    assert "Acme &lt;Works&gt;" in reader_v4.jump(store, root)
    reader_v4.jump(store, root)
    assert read == ["ACME"]
    (root / "ACME.json").write_text('{"name": "Acme Renamed"}', encoding="utf-8")
    assert "Acme Renamed" in reader_v4.jump(store, root) and read == ["ACME", "ACME"]


def test_trust_separates_automations_from_the_step_log(base: str) -> None:
    page = _content(_get(base + "/trust"))
    automations = _section(page, "Scheduled Automations (4)")
    for task in (
        "counterread_loop",
        "counterread_backup",
        "counterread_eval",
        "portfolio_tracker_api",
    ):
        assert f"<tr data-panel='panel-{task}'>" in automations
        panel = automations.split(f"<template id='panel-{task}'", 1)[1].split("</template>", 1)[0]
        assert "What is included" in panel and panel.count("<li><b>") >= 3
        assert "Why runs are not scheduled tasks" in panel
        assert "<span class='role-tag'>Technical details</span>" in panel
    assert "Not logged here" in automations  # the backup keeps no row here: say so
    log = _section(page, "Recent Step &amp; Call Logs")
    rows = re.findall(r"<td class='name'>([^<]+)</td><td>(.*?)</td><td class='num'>(\d+)", log)
    assert {(step, _words(status), int(n)) for step, status, n in rows} == {
        ("AI call", "No answer", 1),
        ("Holdings sync", "Completed", 1),
        ("Main loop pass", "Completed", 1),
        ("Main loop pass", "Partial pass", 1),
        ("Main loop pass", "Queued (quota)", 1),
        ("Readout fact check", "Sent back for rewrite", 1),
        ("Slide deck notes", "Queued (quota)", 1),
    }  # a run 30 days old is outside the window
    assert not any("k-pill" in status for _, status, _ in rows if "Queued" in status)
    assert "k-pill-bad" not in log and "failed" not in log.split("<details", 1)[0]


def test_trust_lists_the_chat_only_tools_with_a_side_panel_each(base: str) -> None:
    page = _content(_get(base + "/trust"))
    order = ("Scheduled Automations", "Chat-only &amp; On-demand Tools", "Recent Step &amp; Call")
    places = [page.index(f"<h2>{title}") for title in order]
    assert places == sorted(places)
    tools = _section(page, "Chat-only &amp; On-demand Tools (4)")
    panels: dict[str, str] = {}
    for tool, title, command in (
        ("ownership_disclosure_scan", "13F & Congress ownership scan", "ownership_scan.py 13f"),
        ("kernel_operate", "On-demand lenses & kernel jobs", "skills/operate/SKILL.md"),
        ("process_scorecard", "Decision journal & process scorecard", "skills/process/SKILL.md"),
        ("positioning_audit", "Ex-post positioning audit", "python -m kernel risk audit"),
    ):
        assert f"<tr data-panel='panel-{tool}'>" in tools
        assert f"<button type='button' class='row'>{html.escape(title)}</button>" in tools
        head, panel = tools.split(f"<template id='panel-{tool}'", 1)[1].split(">", 1)
        panel = panel.split("</template>", 1)[0]
        assert f"data-title='{html.escape(title)}'" in head
        assert "What is included" in panel and panel.count("<li><b>") >= 4
        assert "Why it stays in chat" in panel
        shown, details = panel.split("<details class='qdrawer'>", 1)  # closed until pressed
        assert "<span class='role-tag'>Technical details</span>" in details
        assert command in details and "python -m" not in shown and "SKILL.md" not in shown
        panels[tool] = _words(shown)
    ownership = panels["ownership_disclosure_scan"]
    for said in (
        "divergent positioning",
        "mandates differ",
        "45 days",
        "Short positions are not reported",
        "downloaded automatically from the House Clerk",
        "Senate trades: need a visible browser",
        "never scheduled",
        "nothing from it is stored in the database",
    ):
        assert said in ownership


def test_every_command_the_chat_tools_name_exists() -> None:
    """A command shown in a popout must parse, and a file it names must be in the repository."""
    root = Path(loop.__file__).parents[2]
    for tool in reader_v4.CHAT_TOOLS:
        for line in tool.technical:
            first, *rest = line.split()
            if first.startswith("src/"):
                assert (root / first).is_file(), line
            elif first == "python":
                command, *verbs = rest[2:]
                shown = subprocess.run(
                    [sys.executable, "-m", "kernel", command, "--help"],
                    cwd=root / "src", capture_output=True, text=True, check=True,
                )  # fmt: skip
                for verb in "|".join(verbs).split("|") if verbs else ():
                    assert re.search(rf"\b{verb}\b", shown.stdout), line


@pytest.mark.parametrize(
    ("status", "detail", "plain"),
    [
        ("quota", {}, "Queued (quota)"),
        ("failed", {"reason": "quota_no_api_key"}, "Queued (quota)"),
        ("queued", {"reason": "quota"}, "Queued (quota)"),
        ("queued", {"reason": "auth"}, "Queued (Antigravity unavailable)"),
        ("gate_refused", {}, "Sent back for rewrite"),
        ("refused", {}, "Sent back for rewrite"),
        ("partial", {}, "Partial pass"),
        ("ok", {"note": "LLMError: quota"}, "Completed"),
        ("ok", {"fallback_from": None}, "Completed"),
        ("ok", {"fallback_from": "claude-opus-5-6"}, "Completed (fallback model)"),
        ("graded", {"judge_fallback_from": "claude-opus-5-6"}, "Completed (fallback model)"),
        ("failed", {"reason": "timeout"}, "Did not finish"),
        ("parse_failed", {}, "Did not finish"),
    ],
)
def test_run_statuses_are_plain(status: str, detail: dict[str, str | None], plain: str) -> None:
    row = {"status": status, "detail_json": json.dumps(detail)}
    assert reader_v4.plain_status(row) == plain


def test_a_failed_ai_call_is_not_called_a_stopped_step(store: KernelStore, tmp_path: Path) -> None:
    """The rows ``llm.record`` writes: their cause is in ``runs.reason_code``."""
    for reason in ("quota", "quota_no_api_key", "timeout"):
        llm.record(store, llm.LLMError(reason), ticker="ACME", purpose="readout", prompt="x")
    llm.record(store, llm.Completion("x", "m"), ticker="ACME", purpose="readout", prompt="x")
    log = _content(reader.trust_page(store, tmp_path)).split("<h2>Recent Step", 1)[1]
    rows = re.findall(r"<td class='name'>AI call</td><td>(.*?)</td><td class='num'>(\d+)", log)
    assert {(_words(status), int(n)) for status, n in rows} == {
        ("Completed", 1),
        ("No answer", 2),  # the timeout, and the seeded row with no cause
        ("Queued (quota)", 2),
    }
    assert {_words(s) for s, _ in rows if "k-pill" in s} == {"No answer"}


def test_the_step_log_reads_only_its_seven_days(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.begin()
    store.insert_rows("runs", [_run("llm_call", "ok", days) for days in (40, 8, 6)])
    store.commit()
    since = _stamp(reader_v4.RUN_DAYS)
    assert [r["status"] for r in store.runs("llm_call")] == ["failed", "ok", "ok", "ok"]
    assert [r["status"] for r in store.runs("llm_call", since=since)] == ["failed", "ok"]
    asked: list[str | None] = []
    real = KernelStore.runs

    def bounded(self: KernelStore, job: str, *, since: str | None = None) -> Any:
        asked.append(since)
        return real(self, job, since=since)

    monkeypatch.setattr(KernelStore, "runs", bounded)
    log = reader_v4._run_log(store, [])  # pyright: ignore[reportPrivateUsage]
    rows = re.findall(r"<td class='name'>AI call</td><td>(.*?)</td><td class='num'>(\d+)", log)
    assert {(_words(status), n) for status, n in rows} == {("No answer", "1"), ("Completed", "1")}
    assert asked and None not in asked


def test_other_failed_words_fit_their_job() -> None:
    row = {"status": "failed", "detail_json": "{}"}
    assert reader_v4.plain_status(row, "decision_clarity_eval") == "Below the bar"
    assert reader_v4.plain_status(row, "roster") == "Did not finish"
    row = {"status": "text_only", "detail_json": "{}"}
    assert reader_v4.plain_status(row, "release_text_only") == "Completed"


def test_the_log_names_every_job_the_kernel_writes() -> None:
    """A job missing from the list would leave the log with no warning."""
    written: set[str] = set()
    for path in Path(loop.__file__).parent.glob("*.py"):
        for literal, constant in re.findall(
            r"""["']job["']: (?:"([a-z_]+)"|([A-Z_]+)\b)""", path.read_text(encoding="utf-8")
        ):
            module = importlib.import_module(f"kernel.{path.stem}") if constant else None
            written.add(literal or str(getattr(module, constant)))
    named = set(reader_v4._STEPS)  # pyright: ignore[reportPrivateUsage]
    assert {"llm_call", "owner_bar_grade", "style_drift_grade"} <= written
    assert written <= named


def test_the_automations_named_here_are_the_ones_in_the_repository() -> None:
    schedule = Path(loop.__file__).parent / "schedule"
    tasks = {p.name.removesuffix(".task.xml") for p in schedule.glob("*.task.xml")}
    named = {a.task for a in reader_v4.AUTOMATIONS}
    assert named == tasks | {"portfolio_tracker_api"}


# --- Risk ------------------------------------------------------------------------------------


def _risk(
    store: KernelStore, root: Path, monkeypatch: pytest.MonkeyPatch, tax: dict[str, Any]
) -> str:
    def ladder(*_a: object, **_k: object) -> dict[str, Any]:
        return tax

    store.add_series(
        [
            {"series_key": f"weight:{t}", "ticker": "BOOK", "kind": "weight", "value": w,
             "observed_on": "2026-11-27", "unit": "ratio", "publisher": "test",
             "captured_at": "2026-11-27T00:00:00+00:00"}
            for t, w in (("ACME", 0.8), ("SGOV", 0.2))
        ]
    )  # fmt: skip
    monkeypatch.setattr(risk, "live_tax_ladder", ladder)
    return _content(reader.risk_page(store, root, {}))


def test_an_unread_tracker_is_not_a_missing_cost_basis(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    offline = {"available": False, "reason": "tracker unreachable: positions: URLError"}
    page = _risk(store, tmp_path, monkeypatch, offline)
    card = page.split("Normalized Tax Funding Order", 1)[1].split("Weakest Held", 1)[0]
    card = re.sub(r"<div id='rk-tip[^>]*>.*?</div>", "", card)  # the help text
    assert risk_view.TAX_OFFLINE == "Live tracker only — reconnect Portfolio Tracker for lot tax"
    assert risk_view.TAX_OFFLINE in card and "cost basis" not in card.lower() and "$" not in card
    assert "No cost basis" not in page and "TAX UNVERIFIED" not in card
    assert "URLError" not in card.split("<details", 1)[0]  # the cause stays in the drawer


def test_a_lot_with_no_basis_stays_quarantined_and_no_amount_is_shown(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = {"account_id": 1, "quantity": 10, "market_value": 456789, "tax_treatment": "taxable"}
    held = {
        "ticker": "ACME",
        "market_value": 456789,
        "percent_of_portfolio": 80,
        "accounts": [account],
    }
    ladder = risk.tax_ladder({"positions": [held]}, [], today=dt.date(2026, 11, 29), root=tmp_path)
    page = _risk(store, tmp_path, monkeypatch, ladder)
    row = page.split("Per-holding tax friction details", 1)[1]
    assert "TAX UNVERIFIED" in row and "never assume $0 tax" in page
    assert "456789" not in page and "456,789" not in page
    drawers = re.findall(r"class='role-tag'>([^<]+)<", page)
    assert drawers.count("Diagnostics") == 2 and "Supporting data" in drawers
    shown = re.sub(r"<div id='rk-tip[^>]*>.*?</div>", "", page)  # without the help texts
    assert not re.search(r"\$\d[\d,]{3,}", shown)


def test_risk_is_one_page_of_sections_with_no_rail_and_no_acts(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    offline = {"available": False, "reason": "tracker unreachable: positions: URLError"}
    page = _risk(store, tmp_path, monkeypatch, offline)
    for gone in ("rk-rail", "rk-act", "rk-card", "Act I", "Act IV", "IC Memo"):
        assert gone not in page
    order = [page.index(f"id='{part}'") for part in (
        "summary", "triage", "regimes", "clusters", "whatif", "funding", "holdings")]  # fmt: skip
    assert order == sorted(order)
    strip = _words(page[page.index("<dl class='strip'") : page.index("</dl>")])
    for tile in ("Active risk share", "1-yr 5th pct", "Worst stress", "$0-tax dry powder"):
        assert tile in strip
    queue = page[page.index("id='triage'") : page.index("id='regimes'")]
    found = re.findall(r"<tr data-panel='(panel-risk-\d+)'>", queue)
    assert found and all(f"<template id='{ident}'" in queue for ident in found)
    assert "Assess ACME" in queue and "href='#clusters'" in queue and "href='/c/ACME'" in queue
    for tab, hidden in (("rot-held", ""), ("rot-unheld", " hidden")):
        assert f"data-tab-panel='{tab}' aria-labelledby='tab-{tab}'{hidden}>" in page
    held = page[page.index("id='holdings'") :]
    assert "data-hold-filter='flagged'" in held and "<table class='tbl dense' data-sort>" in held
    assert "data-sleeve='active' data-flagged='1' data-href='/c/ACME'" in held
    bar = reader.risk_page(store, tmp_path, {})
    named = re.search(r"<nav class='secbar'[^>]*>(.*?)</nav>", bar)
    assert named and _words(named[1]) == (
        f"Summary Triage ({len(found)}) Regimes & Shocks Clusters & Exposure What-If "
        "Funding & Rotations Holdings"
    )


def test_the_risk_triage_link_counts_every_line_of_its_queue(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def queue(*_a: object) -> list[dict[str, str]]:
        return [
            {"severity": level, "category": "Posture", "headline": f"Line {level}", "detail": "."}
            for level in ("bad", "warn", "ok")
        ]

    monkeypatch.setattr(risk, "queue", queue)
    page = reader.risk_page(store, tmp_path, {})
    assert "<a href='#triage'>Triage (3)</a>" in page
    assert len(re.findall(r"<tr data-panel='panel-risk-\d+'>", page)) == 3


# --- Triage ----------------------------------------------------------------------------------


def test_triage_shows_one_company_and_leads_back_to_all(base: str, db: Path) -> None:
    kernel = KernelStore.open(db)
    kernel.begin()
    kernel.insert_rows(
        "alerts",
        [{"issuer_id": n, "kind": "disclosure:item_removed", "body": f"Gone at {n}. [q:2026-09-30]",
          "created_at": _stamp(2)} for n in (1, 1, 2)],
    )  # fmt: skip
    kernel.insert_rows(
        "decisions",
        [{"issuer_id": n, "decided_on": "2026-11-01", "action": "buy", "status": "needs_why",
          "created_at": "2026-11-01"} for n in (1, 2)],
    )  # fmt: skip
    kernel.commit()
    kernel.close()
    page = _get(base + "/triage")
    assert [f"href='#{part}'" in page for part in ("fills", "red-team", "alerts")] == [True] * 3
    assert "Showing" not in page and "Gone at 1." in page and "Gone at 2." in page
    assert "Dismiss older than 90 days" in page and "5 open" in page
    only = _content(_get(base + "/triage?t=acme"))
    assert "Showing ACME only · <a href='/triage'>Show all</a>" in only and "3 open" in only
    assert "Gone at 1." in only and "Gone at 2." not in only and "/c/BETA" not in only
    assert "name='next' value='/triage?t=ACME#alerts'" in only
    assert "Dismiss these 2" in only and "Dismiss all for ACME" in only
    # these two close alerts of every company, which this view does not show
    assert "Dismiss this kind" not in only and "Dismiss older than" not in only
    assert "<div class='box'><table class='tbl" in only
    with pytest.raises(urllib.error.HTTPError) as unknown:
        _get(base + "/triage?t=%3Cscript%3E")
    assert unknown.value.code == 404 and "<script>&" not in unknown.value.read().decode()


def test_every_answer_on_one_companys_triage_leads_back_to_it(base: str, db: Path) -> None:
    kernel = KernelStore.open(db)
    kernel.begin()
    kernel.insert_rows(
        "alerts",
        [{"id": n, "issuer_id": 1, "kind": f"disclosure:{kind}", "body": "Gone. [q:2026-09-30]",
          "created_at": _stamp(2)}
         for n, kind in ((1, "item_removed"), (2, "item_removed"), (3, "non_answer_rise"),
                         (4, "non_answer_rise"))],
    )  # fmt: skip
    kernel.insert_rows(
        "decisions",
        [{"id": n, "issuer_id": 1, "decided_on": "2026-11-01", "action": "buy",
          "status": "needs_why", "created_at": "2026-11-01"} for n in (91, 92)],
    )  # fmt: skip
    kernel.insert_rows(
        "journal",
        [{"id": 7, "issuer_id": 1, "kind": "question", "body": "What survives?",
          "created_at": "2026-11-01", "status": "open",
          "detail_json": json.dumps({"source": "red_team", "lens": "one_factor"})}],
    )  # fmt: skip
    kernel.commit()
    kernel.close()

    def forms(path: str) -> list[tuple[str, dict[str, str]]]:
        return [
            (html.unescape(action), {k: html.unescape(v) for k, v in hidden})
            for action, inner in re.findall(
                r"<form[^>]* action='([^']+)'[^>]*>(.*?)</form>", _content(_get(base + path)), re.S
            )
            for hidden in [re.findall(r"type='hidden' name='([^']+)' value='([^']*)'", inner)]
        ]

    only, everyone = forms("/triage?t=ACME"), forms("/triage")
    part = {"decision": "fills", "redteam": "red-team", "alert": "alerts", "alerts": "alerts"}
    assert {action.split("/")[1] for action, _ in only} == set(part)
    for action, hidden in only:
        assert hidden["next"] == f"/triage?t=ACME#{part[action.split('/')[1]]}", action
    assert {hidden.get("next", "/triage") for _, hidden in everyone} == {"/triage"}

    said = {
        "/decision/91/explain": {"note": "Share grows; wrong if it falls twice"},
        "/decision/92/archive": {},
        "/redteam/7/respond": {"action": "defer"},
    }
    kinds = {hidden.get("kind", ""): hidden for action, hidden in only if "alerts" in action}
    assert set(kinds) == {"", "disclosure:item_removed", "disclosure:non_answer_rise"}
    posts = [(action, dict(only)[action] | more) for action, more in said.items()]
    posts += [("/alerts/dismiss", kinds[k]) for k in ("disclosure:item_removed", "")]
    for action, form in posts:
        assert _submit(base + action, form, base) == (303, form["next"]), action
        assert "/triage?t=ACME#" in form["next"]
    assert "1 open" in _content(_get(base + "/triage?t=ACME"))  # the deferred challenge
    # an address off this reader is never followed
    away = {"action": "accept", "next": "//evil.example"}
    assert _submit(f"{base}/redteam/7/respond", away, "https://evil.example")[0] == 403
    assert _submit(f"{base}/redteam/7/respond", away, base) == (303, "/")
