"""``kernel serve``: the owner's read-only reader over a kernel database (loopback only).

Home lists the holdings, the evaluation list and the watchlist; Company is the hub of one
name: its reports by quarter, code verdicts, decisions and tools; ``/r/<id>`` is a full report
beside its reading spine; ``reader_v4`` builds Home, the hub, Library, Explorer and Trust;
``/s/<f|p|d><id>`` is the one source page, which a cite also opens in the side panel;
``/b/<sha>`` serves stored bytes. Writes are owner actions only (POST, same origin, loopback): lists, the DCF editor and its workbook (download, upload, Google Sheets
push and pull, rebuild, assumption pass), Ask with follow-up turns, answers to agents'
open questions (``/review``), and the owner's queues (``/triage``: trades without a reason,
red-team challenges, alerts). Calls outside the database come in as ``Tools``; the long LLM ones
run behind a status page (``/jobs/<id>``). Scripts and styles come from ``/static``: no page
carries a script of its own, and the content policy runs none.
"""

from __future__ import annotations

import datetime as dt
import functools
import json
import mimetypes
import os
import re
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from email.parser import BytesParser
from email.policy import HTTP
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import groupby
from pathlib import Path
from typing import Any, NamedTuple, cast
from urllib.parse import parse_qs, quote, urlsplit
from uuid import uuid4

from kernel import (
    acquire,
    calc,
    commitments,
    dcf,
    dcf_assume,
    dcf_changes,
    dcf_judge,
    dcf_readiness,
    dcf_sheets,
    decisions,
    etf,
    extract,
    factors,
    facts,
    guards,
    insiders,
    loop,
    portfolio,
    prebrief,
    reader_v4,
    review,
    risk,
    risk_view,
    roster,
    segments,
    sweep,
    thesis,
    valuation,
)
from kernel.artifacts import GATE_VERSION
from kernel.reader_style import (
    RAIL_JS,
    THEME_JS,
    controls_css,
    controls_js,
    drawer,
    palette_css,
    shell_css,
    shell_js,
)
from kernel.reader_v4 import cell_grid as _grid
from kernel.reader_v4 import column, grid, sub_head
from kernel.reader_v4 import empty as _empty
from kernel.reader_v4 import number as _number
from kernel.reader_v4 import pct as _pct
from kernel.reader_v4 import pill as _pill
from kernel.store import SCHEMA_VERSION, KernelStore, SchemaVersionError

PORT = 7431
_CITE = re.compile(r"\[(f|p|t|s|d):([A-Za-z0-9_.@-]+)\]")
# After a figure of the analyst's own: "[e:estimate@FY2028]". Its period holds no markup.
_ESTIMATE = re.compile(r"\[e:(estimate|scenario)(?:@([^\]<]*))?\]")
_ESTIMATE_TAGS = {
    "estimate": ("Est.", "Analyst forward estimate"),
    "scenario": ("Scen.", "Analyst scenario"),
}
_SHA = re.compile(r"[0-9a-f]{64}")
_LOCAL_CSS = """
.k-doc { margin: 0 auto; }
.prose h2 { font-size: var(--fs-title); margin: var(--sp-5) 0 var(--sp-2); }
.nowrap { white-space: nowrap; }
.wrap { overflow-wrap: anywhere; }
.mono { font-family: var(--mono); }
td.num { white-space: nowrap; }
a.k-fn + a.k-fn { margin-left: 3px; }
.k-est { color: var(--muted); font-size: var(--fs-caption); white-space: nowrap; }
section { margin-top: var(--sp-5); }
form.inline { display: inline-flex; gap: 4px; margin: 0; }
form.add { display: grid; gap: var(--sp-2); grid-template-columns: 8rem minmax(0, 1fr) auto; }
form.add textarea { min-height: 2.4rem; font: inherit; }
input, select, textarea { font: inherit; background: var(--surface); color: var(--fg);
  border: 1px solid var(--border); border-radius: var(--radius-sm); padding: 3px 6px; }
.scroll { overflow-x: auto; }
dl.kv { display: grid; grid-template-columns: max-content 1fr; gap: 4px var(--sp-3); margin: 0; }
dl.kv dt { color: var(--muted); font-size: var(--fs-caption); }
dl.kv dd { margin: 0; min-width: 0; overflow-wrap: anywhere; }
pre.passage { white-space: pre-wrap; font-family: var(--sans); line-height: 1.5; background: var(--paper);
  padding: var(--sp-3); border-radius: var(--radius); max-height: 32rem; overflow: auto; }
.dcf-tools { display: flex; flex-wrap: wrap; gap: var(--sp-1) var(--sp-2); align-items: center;
  margin-top: var(--sp-2); }
.dcf-tools input { min-width: 0; max-width: 100%; }
form.inline { flex-wrap: wrap; max-width: 100%; }
form.add.ask-more { grid-template-columns: 1fr auto; }
.arm { display: inline-flex; gap: var(--sp-1); align-items: center; flex-wrap: wrap; }
.arm[hidden] { display: none; }
form.add.fact-decide { grid-template-columns: 1fr; max-width: 48rem; }
form.add[hidden] { display: none; }
tr.why td { padding-top: 0; padding-left: var(--sp-4); white-space: normal; }
form.upload input[type=file] { max-width: 100%; }
@media (max-width: 720px) {
  form.add { grid-template-columns: 1fr; }
  form.add textarea, form.add button { grid-column: 1 / -1; }
  form.add.ask-more { grid-template-columns: 1fr; }
  .hide-narrow { display: none; }
}
"""
# ``risk_view`` puts its script in its page: ``risk_page`` takes it out, and ``app.js`` holds it.
_RISK_SCRIPT = risk_view._RISK_JS  # pyright: ignore[reportPrivateUsage]
_CSS_TYPE, _JS_TYPE = "text/css; charset=utf-8", "application/javascript; charset=utf-8"
_STATIC = {  # path: (type, bytes)
    "/static/app.css": (
        _CSS_TYPE,
        f"{palette_css()}{controls_css()}{shell_css()}{_LOCAL_CSS}".encode(),
    ),
    # not deferred: it sets the theme and the rail before the first paint
    "/static/theme.js": (_JS_TYPE, f"{THEME_JS};{RAIL_JS};".encode()),
    "/static/app.js": (
        _JS_TYPE,
        "\n".join(
            (
                controls_js(),
                shell_js(),
                _RISK_SCRIPT.strip().removeprefix("<script>").removesuffix("</script>"),
            )
        ).encode(),
    ),
}


_TRIAGE_LINK = "<a href='/triage'>Triage</a>"
_JUMP_SLOT = "<!--company-->"  # ``_with_count`` puts the company picker here
_RAIL = (  # (path, name, icon)
    ("", "Home", "<path d='M3 9.5 10 3.5l7 6V17h-5v-4.5H8V17H3z'/>"),
    (
        "risk",
        "Risk",
        "<path d='M10 2.8 16.5 5v4.7c0 3.9-2.8 6.4-6.5 7.6-3.7-1.2-6.5-3.7-6.5-7.6V5z'/>"
        "<path d='M10 6.8v3.8M10 13.2v.1'/>",
    ),
    (
        "library",
        "Library",
        "<path d='M3.5 3.5H7v13H3.5zM8.5 3.5H12v13H8.5zM13.3 4.3l3-.7 2 12-3 .8z'/>",
    ),
    (
        "explorer",
        "Explorer",
        "<circle cx='8.7' cy='8.7' r='5.2'/>"
        "<path d='m12.6 12.6 4.4 4.4M6.5 10V8.5M8.7 10V6.5M10.9 10V7.7'/>",
    ),
    (
        "trust",
        "Trust",
        "<circle cx='4.5' cy='5' r='2'/><circle cx='4.5' cy='15' r='2'/>"
        "<circle cx='15.5' cy='10' r='2'/><path d='M6.4 5.8 13.7 9.3M6.4 14.2l7.3-3.5'/>",
    ),
)
_NOTE_MARK = re.compile(r"<a class='k-fn' href='([^']+)'>[^<]*</a>")


class NotFoundError(Exception):
    pass


# --- small HTML helpers ----------------------------------------------------------------------


def _numbered(body: str) -> str:
    """Number the page's cites in reading order, one number per source. The stored token stays
    in the link's address and on the source page; the reading text shows ``[1]``."""
    seen: dict[str, int] = {}

    def mark(match: re.Match[str]) -> str:
        n = seen.setdefault(match[1], len(seen) + 1)
        return f"{match[0].partition('>')[0]} aria-label='Source {n}'>[{n}]</a>"

    return _NOTE_MARK.sub(mark, body)


def _page(
    title: str,
    body: str,
    *,
    fluid: bool = False,
    active: str | None = None,
    report: bool = False,
    ctx: str = "",
    secbar: Sequence[tuple[str, str]] = (),
    refresh: bool = False,
) -> str:
    """The one page shell: rail, topbar, content and the side panel (closed). ``active`` is the
    rail path to mark; a ``report`` brings its own column. ``ctx`` is a company's page links
    (``reader_v4.context``) and ``secbar`` the page's sections, pinned under the topbar.
    ``refresh`` loads the page again every two seconds."""

    def here(path: str) -> str:
        return " aria-current='page'" if path == active else ""

    rail = "".join(
        f"<a href='/{path}'{here(path)} title='{name}' aria-label='{name}'>"
        "<svg viewBox='0 0 20 20' fill='none' stroke='currentColor' "
        f"stroke-width='1.6' aria-hidden='true'>{icon}</svg><span>{name}</span></a>"
        for path, name, icon in _RAIL
    )
    sections = "".join(_anchor(href, escape(label)) for href, label in secbar)
    pinned = f"<nav class='secbar' aria-label='Sections'>{sections}</nav>" if sections else ""
    cls = "k-doc k-doc-fluid" if fluid else "k-doc"
    content = _numbered(body)
    if not report:
        content = f"<main><div class='{cls}'>{content}</div></main>"
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        + ("<meta http-equiv='refresh' content='2'>" if refresh else "")
        + f"<title>{escape(title)} · Counterread</title><script src='/static/theme.js'></script>"
        "<link rel='stylesheet' href='/static/app.css'>"
        "<script src='/static/app.js' defer></script></head><body>"
        "<a class='skip' href='#content'>Skip to the content</a>"
        "<aside class='rail'><div class='rail-top'><a class='brand' href='/'>Counterread</a>"
        "<button type='button' class='rail-tog' aria-label='Collapse the menu'>"
        "<svg viewBox='0 0 20 20' fill='none' stroke='currentColor' stroke-width='1.6' "
        "aria-hidden='true'><path d='M3.5 4.5h13v11h-13zM8 4.5v11'/></svg></button></div>"
        f"<nav aria-label='Main'>{rail}</nav></aside>"
        f"<div class='main'><header class='topbar'>{_JUMP_SLOT}"
        f"<span class='page-title'>{escape(title)}</span>{ctx}"
        f"<span class='triage'>{_TRIAGE_LINK}</span>"
        "<button type='button' class='k-btn k-btn-quiet k-btn-sm theme'>Theme</button></header>"
        f"{pinned}<div class='view' id='content'>{content}</div></div>"
        "<aside class='side-panel' id='side-panel' aria-label='Details' tabindex='-1' hidden></aside>"
        "</body></html>"
    )


def _mast(title: str, meta: str = "") -> str:
    return (
        f"<div class='k-doc-mast'><span class='k-label k-label-mark'>{escape(meta)}</span>"
        f"<h1 class='k-section-title'>{escape(title)}</h1></div>"
    )


def _section(title: str, inner: str, ident: str = "") -> str:
    where = f" id='{ident}'" if ident else ""
    return f"<section{where}><h2 class='k-section-title'>{escape(title)}</h2>{inner}</section>"


def _table(headers: Sequence[str], rows: Sequence[str]) -> str:
    """A plain table, each header on the side of its figures. One of three columns or fewer fits
    a phone without a sideways scroll."""
    cells = re.findall(r"<td([^>]*)>", rows[0]) if rows else []
    figures = [i < len(cells) and "num" in cells[i] for i in range(len(headers))]
    heads = [column(h, num=num) for h, num in zip(headers, figures, strict=True)]
    return grid(heads, rows, cls="text" if len(headers) > 3 else "text slim")


def _reader_path(link: str) -> bool:
    """A path on this reader: one leading slash and no character a browser strips or reads as one."""
    return link.startswith("/") and link[1:2] not in ("/", "\\") and not any(c < " " for c in link)


def _anchor(target: object, inner: str, attrs: str = "") -> str:
    """``inner`` linked to ``target`` when that is a reader path, a page anchor or a web address;
    bare ``inner`` otherwise, so a stored or supplied ``javascript:`` target is never a link."""
    link = str(target or "")
    web = link.startswith(("https://", "http://", "#")) and not any(c < " " for c in link)
    if not (web or _reader_path(link)):
        return inner
    return f"<a{' ' + attrs if attrs else ''} href='{escape(link)}'>{inner}</a>"


def _cites(text: str) -> str:
    """Escape ``text``, turn each cite token into a link to its source, and show each estimate
    token as a quiet tag."""

    def link(match: re.Match[str]) -> str:
        kind, ref = match.group(1), match.group(2)
        href = f"#t-{ref}" if kind == "t" else f"/s/{kind}{ref}"
        return _anchor(href, f"{kind}{escape(ref)}", "class='k-fn'")

    out: list[str] = []
    last = 0
    for match in _CITE.finditer(text):
        out.append(_bold(text[last : match.start()]))
        out.append(link(match))
        last = match.end()
    out.append(_bold(text[last:]))
    return _ESTIMATE.sub(_estimate_tag, "".join(out))


def _estimate_tag(match: re.Match[str]) -> str:
    """The tag of a token in text that ``_bold`` has escaped, the period with it."""
    words, title = _ESTIMATE_TAGS[match[1]]
    period = f" · {match[2]}" if match[2] else ""
    return f"<span class='k-est' title='{title}{period}'>{words}{period}</span>"


def _plain_estimates(text: str) -> str:
    """Estimate tokens as bare words, for a place that takes no markup."""
    return _ESTIMATE.sub(
        lambda match: _ESTIMATE_TAGS[match[1]][0] + (f" · {match[2]}" if match[2] else ""), text
    )


def _bold(text: str) -> str:
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escape(text))


def markdown(body: str, outline: list[reader_v4.Heading] | None = None) -> str:
    """The readout's Markdown subset: ``##`` headings, ``-`` bullets, paragraphs, bold and
    pipe tables (the code-written drivers table). With ``outline``, each ``##`` and ``###``
    opens a section with an id, and the list receives them for the reading spine."""
    html: list[str] = []
    nested: list[str] = []  # the open sections: "rep-sec", then "sub-sec" inside it
    in_list = False
    grid: list[list[str]] = []  # a pipe table being read: its header, then its rows
    lines = body.splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("|"):
            if in_list:
                html.append("</ul>")
                in_list = False
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            if not all(set(cell) <= set("-: ") for cell in cells):  # not the rule under the head
                grid.append(cells)
            ends = index + 1 == len(lines) or not lines[index + 1].strip().startswith("|")
            if ends and grid:
                rows = [
                    f"<tr><td>{_cites(row[0])}</td>"
                    + "".join(f"<td class='num'>{_cites(cell)}</td>" for cell in row[1:])
                    + "</tr>"
                    for row in grid[1:]
                ]
                html.append(_table([_plain_estimates(head) for head in grid[0]], rows))
                grid = []
            continue
        if stripped.startswith("- ") and not in_list:
            html.append("<ul>")
            in_list = True
        elif not stripped.startswith("- ") and in_list:
            html.append("</ul>")
            in_list = False
        if not stripped:
            continue
        if stripped.startswith("#"):
            depth = len(stripped) - len(stripped.lstrip("#"))
            words = stripped.lstrip("# ")
            if outline is None or depth not in (2, 3):
                level = min(depth + 1, 4)
                html.append(f"<h{level}>{_cites(words)}</h{level}>")
                continue
            found = reader_v4.heading(depth, _plain_estimates(words), outline)
            inside = depth == 3 and any(h.level == 2 for h in outline)
            while len(nested) > inside:
                html.append("</section>")
                nested.pop()
            nested.append("sub-sec" if inside else "rep-sec")
            outline.append(found)
            html.append(
                f"<section class='{nested[-1]}' data-spy='{found.slug}'>"
                f"<h{depth} id='{found.slug}'>{_cites(words)}</h{depth}>"
            )
        elif stripped.startswith("- "):
            html.append(f"<li>{_cites(stripped[2:])}</li>")
        else:
            html.append(f"<p>{_cites(stripped)}</p>")
    if in_list:
        html.append("</ul>")
    return "".join(html) + "</section>" * len(nested)


# --- pages -----------------------------------------------------------------------------------


def _latest_readout(store: KernelStore, issuer_id: int) -> sqlite3.Row | None:
    found = store.artifacts_for(issuer_id, loop.KIND)
    periods = [str(row["period_end"]) for row in found if row["period_end"]]
    if not periods:
        return None
    return store.artifact(kind=loop.KIND, issuer_id=issuer_id, period_end=max(periods))


def _changes(store: KernelStore, issuer_id: int) -> tuple[str | None, list[str]]:
    """The latest quarter's case and the rules whose verdict moved since the quarter before. An
    older quarter is not compared: the page would name it the quarter before."""
    periods = store.thesis_periods(issuer_id)
    if not periods:
        return None, []
    latest = {
        str(r["line_key"]): str(r["status"]) for r in store.thesis_checks(issuer_id, periods[0])
    }
    before = reader_v4.quarter_checked_before(store, issuer_id)
    prior = (
        {str(r["line_key"]): str(r["status"]) for r in store.thesis_checks(issuer_id, before)}
        if before
        else {}
    )
    moved = [
        f"{key}: {prior[key]} → {status}"
        for key, status in sorted(latest.items())
        if key in prior and prior[key] != status and not key.startswith(thesis.CASE)
    ]
    return latest.get(thesis.CASE), moved


def _dismiss(alert_id: int, back: str) -> str:
    return (
        f"<form method='post' action='/alert/{alert_id}/dismiss'>"
        f"<input type='hidden' name='next' value='{escape(back)}'>"
        "<button class='k-btn k-btn-quiet k-btn-sm'>dismiss</button></form>"
    )


def _insiders(store: KernelStore, ticker: str) -> str:
    """Open-market insider buying and selling over 90 days (SEC Form 4)."""
    seen = insiders.activity(store, ticker, today=dt.date.today())
    lines = [r for r in seen["lines"] if r.get("code") in {"P", "S"}][:12]
    head = (
        f"<p class='k-label'>Since {escape(seen['since'])}: {seen['buys']} buys "
        f"({seen['bought_shares']:,.0f} shares), {seen['sells']} sells ({seen['sold_shares']:,.0f} shares)</p>"
        + "".join(f"<p>{_cites(line)}</p>" for line in seen["signals"])
    )
    rows = [
        f"<tr><td class='num'>{escape(str(r.get('date') or ''))}</td><td>{escape(str(r.get('owner') or ''))}</td>"
        f"<td>{escape(str(r.get('title') or ''))}</td><td>{'bought' if r.get('code') == 'P' else 'sold'}</td>"
        f"<td class='num'>{_cites(f'{insiders.shares(r):,.0f} ' + str(r['cite']))}</td></tr>"
        for r in lines
    ]
    return head + (_table(["Date", "Insider", "Title", "Trade", "Shares"], rows) if rows else "")


def _loading(row: sqlite3.Row) -> str:
    return f"{float(row['value']):.2f} [s:{row['id']}]"


def _factors(store: KernelStore, ticker: str) -> str:
    rows = [
        f"<tr><td>{escape(str(f))}</td><td class='num'>{_cites(_loading(r))}</td>"
        f"<td>{escape(str(r['publisher']))}</td></tr>"
        for f, r in sorted(
            factors.current(store, ticker).items(), key=lambda kv: -float(kv[1]["value"])
        )
    ]
    return _table(["Factor", "Loading", "By"], rows) if rows else _empty("No factor loadings.")


_SEGMENT_NOTES = {"derived": "d", "restated": "r", "earlier basis": "e"}
_SEGMENT_TITLES = {
    ("segment", segments.REVENUE): "Revenue by segment",
    ("segment", segments.OPERATING): "Operating income by segment",
    ("product", segments.REVENUE): "Revenue by product or service",
    ("geography", segments.REVENUE): "Revenue by geography",
}


def _segment_cell(cell: segments.Cell) -> str:
    note = cell.note or ""
    mark = _SEGMENT_NOTES.get(note, "n" if note.startswith("as ") else "")
    tip = f" title='{escape(note)}'" if note else ""
    if cell.value is None:
        return f"<td class='num k-label'{tip}>unavailable</td>"
    shown = escape(_number(cell.value, None))
    if cell.cite:
        shown = f"<a href='/s/f{escape(cell.cite.strip('[]').partition(':')[2])}'>{shown}</a>"
    return f"<td class='num'{tip}>{shown}{f'<sup>{mark}</sup>' if mark else ''}</td>"


def _segment_history(store: KernelStore, ticker: str) -> str:
    """Quarterly segment tables: each value links to its fact; breaks mark their quarter."""
    out: list[str] = []
    for table in segments.history(store, ticker):
        if len(table.rows) < 2:
            continue
        heads = [
            f"{end[:7]} {kind}{' · break' if end in table.breaks else ''}"
            for end, kind in table.periods
        ]
        rows = [
            f"<tr><td>{escape(name)}</td>{''.join(_segment_cell(c) for c in cells)}</tr>"
            for name, cells in table.rows
        ]
        notes = [
            f"<li>{escape(end[:10])} {escape(str(b.get('kind')))}: "
            f"{escape(', '.join(b.get('before') or []) or 'none')} → "
            f"{escape(', '.join(b.get('after') or []) or 'none')} {_cites(str(b.get('cite') or ''))}</li>"
            for end, b in sorted(table.breaks.items())
        ]
        title = _SEGMENT_TITLES.get((table.axis, table.metric), f"{table.metric} by {table.axis}")
        out.append(
            f"<p class='k-label'>{escape(title)} · {escape(table.currency or 'currency unknown')}</p>"
            + _table(["Member", *heads], rows)
            + (f"<ul>{''.join(notes)}</ul>" if notes else "")
        )
    if not out:
        return _empty("No segment figures in the filings read so far.")
    legend = (
        "d derived from year-to-date figures · r restated by a later filing · "
        "e an earlier basis the latest filing recast · n shown under its earlier name"
    )
    return "".join(out) + f"<p class='k-label'>{escape(legend)}</p>"


def _book_factors(store: KernelStore) -> str:
    got = factors.book_vector(store)
    rows = [
        f"<tr><td>{escape(f)}</td><td class='num'>{v * 100:.1f}%</td>"
        f"<td>{escape(', '.join(t for t, _ in got['top'][f]))}</td></tr>"
        for f, v in got["vector"].items()
    ]
    note = (
        f"<p class='k-label'>{escape(got['status'])}: loadings cover "
        f"{got['covered_weight'] * 100:.0f}% of a {got['total_weight'] * 100:.0f}% book</p>"
    )
    return note + (
        _table(["Factor", "Book weight x loading", "Largest names"], rows) if rows else ""
    )


def _etfs(store: KernelStore, tickers: Sequence[str]) -> str:
    out = ""
    for ticker in tickers:
        got = etf.overlap(store, ticker)
        if got["status"] == "no_holdings":
            continue
        shared = ", ".join(
            f"{s['ticker']} {s['etf_weight'] * 100:.2f}% [s:{s['series_id']}]"
            for s in got["shared"]
        )
        out += (
            f"<p><span class='mono'>{escape(ticker)}</span> holdings {escape(got['as_of'])} "
            f"({escape(got['status'])}, {got['observed_weight'] * 100:.0f}% observed): "
            f"{got['matched_weight'] * 100:.2f}% in names the book holds. {_cites(shared)}</p>"
        )
    return out or _empty("No ETF holdings stored.")


def _refused_drafts(store: KernelStore, since: str, root: Path) -> list[str]:
    """What the fact check stopped, each still open: a newer readout (the page shows an older one
    or none) and the brief of a coming print."""
    out: list[str] = []
    stopped = {
        (a["ticker"], sweep.period(a))
        for a in store.alerts(limit=10_000)
        if a["kind"] == loop.REFUSED_ALERT
    }
    for row in loop.coverage(store, since=since, root=root):
        if "refused" not in row:
            continue
        when = reader_v4.day(row["refused"]["at"])
        spent = (row["ticker"], row["period_end"]) in stopped
        out.append(
            f"<p><a class='name' href='/c/{quote(row['ticker'])}'>{escape(row['ticker'])}</a> "
            f"The fact check refused a newer draft of the readout for the quarter ended "
            f"{escape(reader_v4.day(row['period_end']))}, on {escape(when)}."
            + (" No more tries on this evidence." if spent else "")
            + f"</p>{_gate_failures(row['refused']['failures'])}"
        )
    briefs: dict[tuple[str, str], list[dict[str, str]]] = {}
    for run in store.runs(prebrief.KIND):  # the latest refusal per print wins
        detail = json.loads(run["detail_json"] or "{}")
        if run["status"] == "refused":
            briefs[(detail.get("ticker"), detail.get("period_end"))] = detail.get("failures", [])
    for ticker in loop.covered(store, root) if briefs else []:
        plan, issuer_id = prebrief.schedule(store, ticker), store.issuer_id(ticker)
        if plan is None or issuer_id is None or prebrief.printed(store, plan):
            continue
        failed = briefs.get((ticker, plan.period_end))
        saved = store.artifact(kind=prebrief.KIND, issuer_id=issuer_id, period_end=plan.period_end)
        if failed is not None and saved is None:
            out.append(
                f"<p><a class='name' href='/c/{quote(ticker)}'>{escape(ticker)}</a> The fact check "
                f"refused the pre-earnings brief for the print of "
                f"{escape(reader_v4.day(plan.expected_print))}.</p>{_gate_failures(failed)}"
            )
    return out


def today(store: KernelStore, since: str, root: Path) -> str:
    """Home: what waits for the owner, the holdings, and the two lists of names not held."""
    asked = sum(q["answer"] is None for q in review.questions(store))
    waiting = [
        *([f"<p><a href='/review'>Open questions for you: {asked}</a></p>"] if asked else []),
        *_refused_drafts(store, since, root),
    ]
    notices = "".join(f"<div class='notice'>{line}</div>" for line in waiting)
    if notices:
        notices = f"<section class='box' aria-label='Needs your attention'>{notices}</section>"
    dropped = ", ".join(
        f"<a class='mono' href='/c/{quote(t)}'>{escape(t)}</a>" for t in loop.uncovered(store, root)
    )
    if dropped:
        dropped = (
            "<p class='note'>The loop no longer reads these names (sold, or missing from the "
            f"tracker): {dropped}.</p>"
        )
    return _page(
        "Home",
        reader_v4.home(store, root, notices=notices, dropped=dropped),
        active="",
        fluid=True,
        secbar=reader_v4.HOME_BAR,
    )


def review_page(store: KernelStore) -> str:
    """Open questions an agent put to the owner, each with an answer form; answered ones after."""
    found = review.questions(store)
    rows: list[str] = []
    for q in found:
        title = _anchor(q.get("link"), escape(str(q["title"])))
        said = (
            f"<p><span class='k-state'>answered</span> {escape(str(q['answer']))}</p>"
            if q["answer"] is not None
            else "<form class='add ask-more' method='post' action='/review'>"
            f"<input type='hidden' name='key' value='{escape(q['key'])}'>"
            "<textarea name='answer' required aria-label='Answer' placeholder='Answer'></textarea>"
            "<button class='k-btn k-btn-primary'>Answer</button></form>"
        )
        rows.append(
            f"<tr><td><strong>{title}</strong><p>{escape(str(q.get('summary') or ''))}</p>"
            f"{said}</td><td class='num mono'>{escape(str(q.get('date') or ''))}</td></tr>"
        )
    asked = sum(q["answer"] is None for q in found)
    return _page(
        "Questions",
        _mast("Questions from agents", f"{asked} open")
        + "<p class='k-label'>Your answer is recorded for the agent that asked; nothing runs.</p>"
        + (_table(["Question", "Asked"], rows) if rows else _empty("No question is waiting.")),
    )


# --- triage: the owner's three queues --------------------------------------------------------


class Queues(NamedTuple):
    trades: list[sqlite3.Row]  # decisions a tracker fill opened with no reason (``needs_why``)
    challenges: list[tuple[sqlite3.Row, dict[str, Any]]]  # open red-team question, its detail
    alerts: list[sqlite3.Row]

    @property
    def total(self) -> int:
        return len(self.trades) + len(self.challenges) + len(self.alerts)


def queues(store: KernelStore, issuer_id: int | None = None) -> Queues:
    """What waits for the owner, for one company when ``issuer_id`` is given."""
    challenges = [
        (row, detail)
        for row in store.journal(issuer_id=issuer_id, status="open")
        if row["kind"] == "question"
        for detail in [cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))]
        if detail.get("source") == "red_team"
    ]
    alerts = sweep.shown(store.alerts(issuer_id=issuer_id, limit=10_000))
    trades = store.decisions(issuer_id=issuer_id, status="needs_why")
    return Queues(trades, challenges, alerts)


def _with_count(store: KernelStore, html: str, root: Path) -> str:
    """A page with the company picker and the open triage count beside its header link."""
    html = html.replace(_JUMP_SLOT, reader_v4.jump(store, root), 1)
    total = queues(store).total
    if not total:
        return html
    badge = f"<a href='/triage'>Triage <span class='k-pill k-pill-warn'>{total}</span></a>"
    return html.replace(_TRIAGE_LINK, badge, 1)


def _name(ticker: object) -> str:
    return holding_link(str(ticker)) if ticker else "The book"


def _trade_row(row: sqlite3.Row, back: str) -> str:
    base = f"/decision/{row['id']}"
    hidden = f"<input type='hidden' name='next' value='{escape(back)}'>"
    size = f"${float(row['size_usd']):,.0f}" if row["size_usd"] is not None else "unavailable"
    return (
        f"<tr><td>{_name(row['ticker'])}</td><td>{escape(str(row['action']).capitalize())}</td>"
        f"<td class='nw'>{escape(str(row['decided_on'])[:10])}</td><td class='num'>{size}</td>"
        f"<td><form class='add fact-decide' method='post' action='{base}/explain'>{hidden}"
        "<textarea name='note' rows='2' required aria-label='Why' placeholder='Why you made "
        "this trade, and what would prove it wrong'></textarea>"
        "<div><button class='k-btn k-btn-primary k-btn-sm'>Save the reason</button></div></form>"
        + _armed(
            f"{base}/archive",
            "Archive",
            "The trade leaves this list with no reason on record.",
            hidden,
        )
        + "</td></tr>"
    )


def _challenge_body(row: sqlite3.Row, detail: Mapping[str, Any], back: str) -> str:
    """A challenge in full, and the form that answers it."""
    deferred = bool(detail.get("defer_count"))
    said = "".join(
        f"<p><span class='k-label'>{label}</span> {_cites(str(text))}</p>"
        for label, text in (
            ("Attack", detail.get("attack")),
            ("Question", row["body"]),
            ("Proposed change", detail.get("proposed_change")),
        )
        if text
    )
    buttons = " ".join(
        f"<button class='k-btn k-btn-quiet k-btn-sm' name='action' value='{action}'>{label}</button>"
        for action, label in (("accept", "Accept"), ("refute", "Refute"), ("defer", "Defer once"))
        if not (deferred and action == "defer")
    )
    return (
        f"{said}<form class='add fact-decide' method='post' action='/redteam/{row['id']}/respond'>"
        f"<input type='hidden' name='next' value='{escape(back)}'>"
        "<textarea name='note' rows='2' aria-label='Note' "
        "placeholder='Your note (needed to refute)'></textarea>"
        f"<div>{buttons}</div></form>"
    )


def _challenge_row(row: sqlite3.Row, detail: Mapping[str, Any], back: str) -> str:
    lens = str(detail.get("lens") or "unknown lens").replace("_", " ")
    return (
        f"<tr><td>{_name(row['ticker'])}</td><td>{reader_v4.severity(detail)[1]}</td>"
        f"<td>{escape(lens)}</td><td class='nw'>{escape(str(row['created_at'])[:10])}</td>"
        f"<td class='wrap'><strong>{escape(str(detail.get('title') or ''))}</strong>"
        f"{' ' + _pill('deferred') if detail.get('defer_count') else ''}"
        f"{_challenge_body(row, detail, back)}</td></tr>"
    )


def _bulk(button: str, warning: str, **fields: str) -> str:
    hidden = "".join(
        f"<input type='hidden' name='{name}' value='{escape(value)}'>"
        for name, value in fields.items()
    )
    return _armed("/alerts/dismiss", button, warning, hidden)


def _alert_queue(rows: Sequence[sqlite3.Row], back: str, *, only: bool) -> str:
    """Open alerts by name, then kind, each kind with its own dismiss button (they wait for the
    owner, so none is folded); above them, one kind or one age across every name. ``only`` leaves
    those two out: the page shows one company, and they would close alerts it does not show."""
    if not rows:
        return _empty("No open alert.")
    named: dict[str, dict[str, list[sqlite3.Row]]] = {}
    for row in rows:
        named.setdefault(str(row["ticker"] or ""), {}).setdefault(str(row["kind"]), []).append(row)
    kinds = sorted({str(r["kind"]) for r in rows})
    options = "".join(
        f"<option value='{escape(k)}'>{escape(sweep.label(k))}</option>" for k in kinds
    )
    gone = "They leave every page and stay on record."
    out: list[str] = []
    if not only:
        out.append(
            "<div class='k-toolbar'>"
            + _armed(
                "/alerts/dismiss",
                "Dismiss this kind",
                f"Every name's open alerts of this kind close. {gone}",
                f"<select name='kind' aria-label='Alert kind'>{options}</select>",
            )
            + "".join(
                _bulk(
                    f"Dismiss older than {days} days",
                    f"Every name's alerts found more than {days} days ago close. {gone}",
                    older_than_days=str(days),
                )
                for days in (90, 180)
            )
            + "</div>"
        )
    heads = [column("Quarter"), column("What changed"), "<th></th>"]
    for ticker, by_kind in sorted(named.items()):
        count = sum(len(found) for found in by_kind.values())
        warning = f"All {count} close. {gone}"
        lines: list[str] = []
        for kind, found in sorted(by_kind.items(), key=lambda kv: sweep.rank(kv[1][0])):
            label = sweep.label(kind)
            every = (
                _bulk(
                    f"Dismiss these {len(found)}",
                    f"{ticker} {label}. {gone}",
                    ticker=ticker,
                    kind=kind,
                    next=back,
                )
                if ticker and len(found) > 1
                else ""
            )
            lines.append(
                f"<tr class='grp'><td colspan='2' title='{escape(sweep.definition(kind))}'>"
                f"{escape(label.capitalize())} ({len(found)})</td><td class='act'>{every}</td></tr>"
            )
            lines += [
                f"<tr><td class='nw'>{escape(sweep.period(r))}</td>"
                f"<td class='wrap'>{_cites(sweep.plain(str(r['body'])))}</td>"
                f"<td class='act'>{_dismiss(int(r['id']), back)}</td></tr>"
                for r in found
            ]
        out.append(
            f"<div class='sec-head'><h3 class='k-label'>{_name(ticker)} · {count} open</h3>"
            + (
                _bulk(f"Dismiss all for {ticker}", warning, ticker=ticker, next=back)
                if ticker
                else ""
            )
            + "</div>"
            + grid(heads, lines, cls="text")
        )
    meanings = "".join(
        f"<dt>{escape(sweep.label(k))}</dt><dd>{escape(sweep.definition(k))}</dd>"
        for k in kinds
        if sweep.definition(k)
    )
    if meanings:
        out.append(drawer("Methodology", "What these measure", f"<dl class='kv'>{meanings}</dl>"))
    return "".join(out)


TRIAGE_BAR = (
    ("#fills", "Unexplained Trades"),
    ("#red-team", "Red-Team Queue"),
    ("#alerts", "Disclosure Alerts"),
)


def triage_page(store: KernelStore, ticker: str = "") -> str:
    """What waits for the owner: trades without a reason, red-team challenges, open alerts; for
    one company when ``ticker`` names one."""
    ticker = ticker.strip().upper()
    issuer_id = store.issuer_id(ticker) if ticker else None
    if ticker and issuer_id is None:
        raise NotFoundError(ticker)
    if issuer_id is not None:
        ticker = store.ticker(issuer_id)
    found = queues(store, issuer_id)
    trades, challenges, alerts = found
    scope = (
        f"<p class='note'>Showing {escape(ticker)} only · <a href='/triage'>Show all</a></p>"
        if ticker
        else ""
    )

    def back(part: str) -> str:
        """Where an answer in queue ``part`` leads: this same view, one company's or all."""
        return f"/triage?t={quote(ticker)}#{part}" if ticker else "/triage"

    return _page(
        "Triage",
        _mast("Triage", f"{found.total} open")
        + scope
        + "<section id='fills'>"
        + sub_head("Trades without a reason", str(len(trades)))
        + (
            grid(
                [
                    column("Ticker"),
                    column("Side"),
                    column("Date"),
                    column("Amount", num=True),
                    column("Reason"),
                ],
                [_trade_row(r, back("fills")) for r in trades],
                cls="text",
            )
            + "<p class='note'>A reason is saved as you wrote it. Its clarity is scored later.</p>"
            if trades
            else _empty("Every trade has a reason.")
        )
        + "</section><section id='red-team'>"
        + sub_head("Red-team challenges", str(len(challenges)))
        + (
            _table(
                ["Ticker", "Severity", "Lens", "Asked", "Challenge"],
                [_challenge_row(row, detail, back("red-team")) for row, detail in challenges],
            )
            + "<p class='note'>Accepting a challenge to a name records a hold decision with the "
            "proposed change. A challenge can be deferred once.</p>"
            if challenges
            else _empty("No open challenge.")
        )
        + "</section><section id='alerts'>"
        + sub_head("Disclosure alerts", str(len(alerts)))
        + _alert_queue(alerts, back("alerts"), only=bool(ticker))
        + "</section>",
        fluid=True,
        secbar=TRIAGE_BAR,
    )


def _explain_or_archive(
    store: KernelStore, decision_id: int, verb: str, form: Mapping[str, str]
) -> None:
    """One action on an unexplained trade. A row that has left the queue is refused: a second
    press of a stale page must not append a note twice or archive an explained trade."""
    rows = store.decisions(ids=[decision_id])
    if not rows or rows[0]["status"] != "needs_why":
        raise ValueError(f"decision {decision_id} is not waiting for a reason")
    if verb == "explain":
        decisions.explain(store, decision_id, note=form.get("note", ""), allow_thin=True)
    elif verb == "archive":
        decisions.archive(store, decision_id)
    else:
        raise ValueError(f"unknown decision action {verb!r}")


def _dismiss_matching(store: KernelStore, form: Mapping[str, str]) -> None:
    """Close the open alerts that meet every filter the form gives (name, kind, age)."""
    age = form.get("older_than_days", "").strip()
    if age and not age.isdecimal():
        raise ValueError("give the age as a whole number of days")
    store.begin()
    store.resolve_alerts_bulk(
        dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        ticker=form.get("ticker", "").strip().upper() or None,
        kind=form.get("kind", "").strip() or None,
        older_than_days=int(age) if age else None,
    )
    store.commit()


def _claim_row(
    claim: commitments.Claim, outcome: commitments.Outcome | None, names: Mapping[str, str]
) -> str:
    said = reader_v4.said(claim)
    status = outcome.status if outcome else "open"
    if status == "cannot_judge" and claim.target > dt.date.today().isoformat():
        status = "open"  # its quarter has not ended
    reported = (
        f" <a href='/s/f{outcome.reported_fact_id}'>{_number(outcome.reported, claim.unit)}</a>"
        if outcome and outcome.reported_fact_id is not None
        else ""
    )
    words = commitments.stating(claim) or "No one sentence holds this figure. Open the source."
    return (
        f"<tr data-href='/s/f{claim.fact_id}'>"
        f"<td>{escape(reader_v4.metric_name(claim.metric_key, None, names))}</td>"
        f"<td><a href='/s/f{claim.fact_id}' title='{escape(words)}'>{escape(said)}</a></td>"
        f"<td class='nw' data-v='{escape(claim.made)}'>{escape(reader_v4.day(claim.made))}</td>"
        f"<td class='nw' data-v='{escape(claim.target)}'>{escape(reader_v4.day(claim.target))}</td>"
        f"<td data-v='{escape(status)}'>{_pill(status)}{reported}</td></tr>"
    )


def _commitments(
    store: KernelStore, ticker: str, issuer_id: int, root: Path
) -> tuple[str, int, int]:
    """Guidance on a material metric that is open or recent, the older and minor rest in a
    drawer; how many claims are on file, and how many are shown."""
    said = commitments.claims(store, ticker)
    if not said:
        return _empty("No commitment is on file."), 0, 0
    names = reader_v4.metric_names(store, issuer_id)
    outcomes = {
        o.claim.fact_id: o
        for target in {c.target for c in said}
        for o in commitments.judge(store, ticker, target)
    }
    shown, folded = commitments.material_claims(
        said, commitments.targets(store, issuer_id, root), dt.date.today().isoformat()
    )
    heads = [
        column("Metric", sort=True),
        column("Said", sort=True),
        column("Made", sort=True, first="descending"),
        column("Due", sort=True),
        column("Outcome", sort=True),
    ]

    def listed(part: Sequence[commitments.Claim]) -> str:
        newest = sorted(part, key=lambda c: (c.made, c.fact_id), reverse=True)
        rows = [_claim_row(c, outcomes.get(c.fact_id), names) for c in newest]
        return grid(heads, rows, sort=True, cls="text")

    html = listed(shown) if shown else _empty("No open or recent commitment on a material metric.")
    if folded:
        html += drawer("Supporting data", "Older and minor commitments", listed(folded))
    return html, len(said), len(shown)


def _gate_failures(failures: Sequence[Mapping[str, str]]) -> str:
    items = "".join(
        f"<li>{escape(f.get('reason', ''))} {escape(f.get('figure', ''))}</li>" for f in failures
    )
    count = f"{len(failures)} fact check{'' if len(failures) == 1 else 's'} failed"
    return f"<p>{_pill('refused')} {count}</p>" + drawer(
        "Technical details", "Each failed check", f"<ul>{items}</ul>"
    )


def _rule_rows(checks: Sequence[sqlite3.Row], owner: thesis.Thesis | None) -> list[str]:
    rows: list[str] = []
    for check in checks:
        key = str(check["line_key"])
        rule = owner.rules.get(key.split("@")[0]) if owner else None
        cited = json.loads(check["citations_json"] or "{}")
        quarters = "<br>".join(
            f"<a href='/s/f{q[3]}'>{escape(str(q[1]))} {_number(q[2], rule.unit if rule else None)}</a>"
            if len(q) > 3 and q[3]
            else escape(str(q[1]))
            for q in cited.get("quarters", [])
        )
        label = escape(rule.narrative if rule and rule.narrative else key.replace("_", " "))
        soft = " <span class='k-chip'>soft</span>" if rule and rule.soft else ""
        rows.append(
            f"<tr id='t-{escape(key)}'><td title='{escape(key)}'>{label}{soft}</td>"
            f"<td>{_pill(str(check['status']))}"
            f"<br><small>{escape(str(check['reason'] or '').replace('_', ' '))}</small></td>"
            f"<td class='num nowrap'>{quarters}</td></tr>"
        )
    return rows


def _guard_check(
    store: KernelStore, ticker: str, issuer_id: int, owner: thesis.Thesis | None
) -> str:
    """Rules that cannot do their job on the last 8 quarters, from the loop's newest daily
    guard audit (``guards.record``); the page never re-judges the quarters itself. A finding is
    shown in full, in plain words; with none, one line says so."""
    run = store.last_detail(guards.JOB)
    detail = cast(dict[str, Any], json.loads(run["detail_json"] or "{}")) if run else {}
    bare = cast(dict[str, str], detail.get("naked") or {}).get(ticker.upper())
    names = reader_v4.metric_names(store, issuer_id) if bare or detail.get("flagged") else {}
    naked = ""
    if bare:
        plain = reader_v4.plain_text(bare, names)
        stored = reader_v4.stored_text(bare, plain)
        naked = (
            f"<div class='box notice'><p>{_pill('naked_position')} Held, but {plain}</p>"
            + (drawer("Technical details", "Stored finding", stored) if stored else "")
            + "</div>"
        )
    quiet = "<section><p class='note'>Guard check: {}</p></section>"
    if owner is None:
        return _section("Guard check", naked) if naked else ""
    if ticker.upper() not in detail.get("tickers", []):
        return quiet.format("Not audited yet. The loop audits the guards once a day.")
    when = f"Audited {reader_v4.day(run['started_at'])}" if run else ""
    rows = [cast(dict[str, Any], a) for a in detail.get("flagged", [])]
    flagged = [a for a in rows if a.get("ticker") == ticker.upper()]
    if not flagged:
        if naked:
            return _section("Guard check", naked)
        return quiet.format(f"every rule can fire on the last 8 quarters. {escape(when)}.")
    lines: list[str] = []
    for item in flagged:
        hits = [cast(dict[str, str], hit) for hit in item.get("hits", [])][:2]
        found = "".join(
            f"<li>{escape(hit['where'])}: <a href='/s/{escape(hit['ref'])}'>source</a> "
            f"“{escape(hit['text'][:140])}”</li>"
            if hit["ref"].startswith("p")
            else f"<li>Stored as <code class='wrap'>{escape(hit['ref'])}</code>"
            f" ({escape(hit['where'])})</li>"
            for hit in hits
        )
        plain = reader_v4.plain_text(str(item["why"]), names)
        stored = reader_v4.stored_text(str(item["why"]), plain)
        if found or stored:  # the evidence stays folded behind the finding
            found = drawer(
                "Technical details",
                f"Where the wording is ({len(hits)})" if found else "Stored finding",
                (f"<ul>{found}</ul>" if found else "") + stored,
            )
        valued = sum(value is not None for value in item.get("values", []))
        name = reader_v4.rule_name(str(item["rule_id"]), owner.rules.get(str(item["rule_id"])))
        lines.append(
            f"<tr><td>{escape(name)}</td><td class='nw'>{_pill(str(item['verdict']))}</td>"
            f"<td class='wrap'>{plain}<div class='sub'>{valued} of "
            f"{len(item.get('quarters', []))} quarters with a value</div>{found}</td></tr>"
        )
    return _section(
        f"Guard check ({len(flagged)})",
        f"<p class='note'>These rules cannot fire as written. {escape(when)}.</p>{naked}"
        + grid([column(h) for h in ("Rule", "Finding", "Why")], lines, cls="text"),
    )


def _refused_readouts(store: KernelStore, ticker: str, shown: str) -> str:
    """A newer readout draft the fact check refused, for a quarter not older than the one shown."""
    out = ""
    for stuck in store.refusals("readout", loop.KIND):
        quarter = str(stuck["period_end"])[:10]
        if stuck["ticker"] == ticker and quarter >= shown:
            out += (
                "<div class='notice'><p>The fact check refused a newer draft of the readout for the "
                f"quarter ended {escape(reader_v4.day(quarter))}, on "
                f"{escape(reader_v4.day(stuck['started_at']))}.</p>"
                f"{_gate_failures(json.loads(stuck['failures'] or '[]'))}</div>"
            )
    return f"<div class='box add-row' role='status'>{out}</div>" if out else ""


def _company_tools(store: KernelStore, ticker: str, issuer_id: int) -> str:
    """The write forms and the archive: each a closed drawer, opened by a link to its section."""
    decided = _fact_decisions(store, issuer_id)
    review_why = loop.dcf_review(store).get(ticker)
    return (
        "<section id='dcf' data-unfold>"
        + (
            f"<div class='box notice'><p>{_pill('watch')} The DCF needs your review since the last "
            f"print: {escape(review_why)}</p></div>"
            if review_why
            else ""
        )
        + reader_v4.dcf_summary(store, issuer_id, ticker)
        + drawer(
            "Supporting data",
            "DCF workbench, editor &amp; Google Sheets sync",
            dcf_panel(store, ticker),
        )
        + "</section>"
        + drawer(
            "Supporting data",
            "Insider trades &amp; business factors",
            _section("Insider trades", _insiders(store, ticker))
            + _section("Business factors", _factors(store, ticker)),
        )
        + (
            drawer("Technical details", "Fact overrides &amp; resolver decisions", decided)
            if decided
            else ""
        )
        + drawer(
            "Technical details",
            "Upload issuer document &amp; Ask",
            _section("Add an issuer document", _upload_form(ticker))
            + _section(
                "Ask", _ask_form(ticker) + "<p class='note'><a href='/a'>Earlier questions</a></p>"
            ),
        )
    )


def company(store: KernelStore, ticker: str, root: Path) -> str:
    """The hub of one name: reports by quarter, rules, decisions, challenges, commitments."""
    named = reader_v4.company_of(store, ticker, root)
    if named is None:
        raise NotFoundError(ticker)
    ticker, issuer_id = named.ticker, named.issuer_id
    readout, owner = _latest_readout(store, issuer_id), thesis.get(ticker, root)
    waiting = queues(store, issuer_id)
    said, claims, shown = _commitments(store, ticker, issuer_id, root)
    here = f"/c/{quote(ticker)}#red-team"
    parts = reader_v4.HubParts(
        refused=_refused_readouts(
            store, ticker, str(readout["period_end"])[:10] if readout else ""
        ),
        owner=owner,
        moved=_changes(store, issuer_id)[1],
        guard=_guard_check(store, ticker, issuer_id, owner),
        challenges=waiting.challenges,
        challenge=functools.partial(_challenge_body, back=here),
        alerts=len(waiting.alerts),
        commitments=said,
        claims=claims,
        shown_claims=shown,
        segments=_segment_history(store, ticker),
        valuation=_stored_valuation(store, issuer_id),
        tools=_company_tools(store, ticker, issuer_id),
    )
    body, bar = reader_v4.company_hub(store, named, parts)
    return _page(
        named.title,
        body,
        fluid=True,
        ctx=reader_v4.context(store, issuer_id, ticker, "hub"),
        secbar=bar,
    )


def artifact_page(store: KernelStore, artifact_id: int, root: Path = thesis.DEFAULT_ROOT) -> str:
    """One stored report, whatever its kind, beside its reading spine and edition audit."""
    row = store.artifact_by_id(artifact_id)
    if row is None:
        raise NotFoundError(str(artifact_id))
    ticker, name = str(row["ticker"] or ""), reader_v4.kind_name(row["kind"])
    ended = reader_v4.day(row["period_end"])
    body = str(row["body_md"]).strip()
    title = " · ".join(filter(None, (ticker, name)))
    kicker = " · ".join(filter(None, (name, ticker, ended)))
    if body.startswith("# "):  # the report's own headline
        first, _, body = body.partition("\n")
        title = reader_v4.heading(2, first[2:], []).text
    outline: list[reader_v4.Heading] = []
    prose = markdown(body, outline)
    panels = ""
    if ticker:  # the verdict table is on the company page, so a rule cite leads there
        prose = prose.replace("href='#t-", f"href='/c/{quote(ticker)}#t-")
        panels = _rule_panels(store, row, root)
    shown = reader_v4.report(
        kicker=kicker,
        title=title,
        prose=prose,
        outline=outline,
        audit=reader_v4.edition(store, row),
    )
    page_title = " ".join(filter(None, (ticker, name.lower() if ticker else name)))
    ctx = (
        reader_v4.context(store, int(row["issuer_id"]), ticker, str(row["kind"])) if ticker else ""
    )
    return _page(page_title, shown + panels, active="library", report=True, ctx=ctx)


def _rule_panels(store: KernelStore, row: sqlite3.Row, root: Path) -> str:
    """The verdict behind each thesis rule a report cites, for the side panel."""
    refs = {ref for kind, ref in _CITE.findall(str(row["body_md"])) if kind == "t"}
    issuer_id, wanted = int(row["issuer_id"]), facts.iso_date(row["period_end"])
    ended = facts.nearest_end(store.thesis_periods(issuer_id), wanted) if refs and wanted else None
    if ended is None:
        return ""
    checks = {str(c["line_key"]): c for c in store.thesis_checks(issuer_id, ended)}
    owner = reader_v4.owner_thesis(str(row["ticker"]), root)
    out: list[str] = []
    for ref in sorted(refs):
        key = ref if ref in checks else next((k for k in checks if k.split("@")[0] == ref), None)
        if key is None:
            continue
        cells = "".join(_rule_rows([checks[key]], owner)).replace(f" id='t-{escape(key)}'", "")
        link = f"<a href='/c/{quote(str(row['ticker']))}'>All thesis rules</a>"
        out.append(
            f"<template id='panel-rule-{escape(ref)}' data-title='Thesis rule' "
            f"data-kicker='Checked in code · quarter ended {escape(reader_v4.day(ended))}'>"
            f"{_table(['Rule', 'Verdict', 'Quarters'], [cells])}<p>{link}</p></template>"
        )
    return "".join(out)


_SNAPSHOT_CIK = re.compile(r"/companyfacts/CIK0*(\d+)\.json$")
_ACCESSION = re.compile(r"\d{10}-\d{2}-\d{6}")


def _snapshot_filing(doc: sqlite3.Row, locator: Mapping[str, Any]) -> tuple[str, str] | None:
    """(accession, EDGAR index page) of the filing a companyfacts figure came from: the
    snapshot holds the figures of every filing, so its own URL names none of them."""
    cik = _SNAPSHOT_CIK.search(str(doc["url"] or ""))
    accession = str(locator.get("accn") or locator.get("accession") or "")
    if cik is None or not _ACCESSION.fullmatch(accession):
        return None
    folder = acquire.SEC_ARCHIVE_URL.format(cik=cik[1], folder=accession.replace("-", ""))
    return accession, f"{folder}{accession}-index.htm"


def _document_block(doc: sqlite3.Row, locator: Mapping[str, Any] | None = None) -> str:
    """The stored document; ``locator`` says where in it a figure or passage is."""
    locator = locator or {}
    page, sha = locator.get("page"), doc["sha256"]
    accession, url, filed = doc["accession"], doc["url"], doc["filed_at"] or doc["fetched_at"]
    if filing := _snapshot_filing(doc, locator):
        accession, url = filing
        filed = locator.get("filed") or filed
    link = (
        f"<a class='k-btn k-btn-quiet k-btn-sm' href='/b/{sha}{f'#page={page}' if page else ''}'>"
        "Open stored bytes</a>"
        if sha
        else "<span class='k-empty'>bytes not stored</span>"
    )
    return (
        "<dl class='kv'>"
        f"<dt>Document</dt><dd class='mono'><a href='/s/d{doc['id']}'>d{doc['id']}</a> {escape(str(doc['kind']))}</dd>"
        f"<dt>Period</dt><dd class='mono'>{escape(str(doc['period_end'] or '—'))}</dd>"
        f"<dt>Filed</dt><dd class='mono'>{escape(str(filed or '—'))}</dd>"
        f"<dt>Accession</dt><dd class='mono'>{escape(str(accession or '—'))}</dd>"
        f"<dt>Source</dt><dd>{_source_link(str(url or ''))}</dd></dl><p>{link}</p>"
    )


def _source_link(url: str) -> str:
    """A web source links out; a local file's locator (``file:<name>#sha256=``) is text."""
    if url.startswith(("https://", "http://")):
        return _anchor(url, escape(url), "rel='noreferrer'")
    return f"<span class='mono wrap'>{escape(url or '—')}</span>"


def _locator(locator: dict[str, Any]) -> str:
    return " ".join(
        f"{key} {value}" for key, value in locator.items() if key not in {"current", "extractor"}
    )


def _passage_block(passage: sqlite3.Row, highlight: dict[str, Any] | None = None) -> str:
    locator = json.loads(passage["locator_json"] or "{}")
    loaded: object = json.loads(passage["cells_json"]) if passage["cells_json"] else None
    if isinstance(loaded, dict):  # one record (an insider transaction): field and value rows
        record = cast(dict[str, Any], loaded)
        inner = _table(
            ["Field", "Value"],
            [
                f"<tr><td>{escape(k.replace('_', ' '))}</td><td>{escape(str(v))}</td></tr>"
                for k, v in record.items()
            ],
        )
    elif isinstance(loaded, list) and loaded:
        cells = [cast(dict[str, Any], c) for c in cast(list[object], loaded) if isinstance(c, dict)]
        rows: dict[int, dict[int, Any]] = {}
        labels: dict[int, str] = {}
        headers: dict[int, str] = {}
        for cell in cells:
            rows.setdefault(int(cell["row"]), {})[int(cell["col"])] = cell
            labels[int(cell["row"])] = str(cell.get("label") or "")
            headers[int(cell["col"])] = str(cell.get("header") or "")
        cols = sorted(headers)
        mark = (highlight or {}).get("row"), (highlight or {}).get("col")
        body = [
            f"<tr><td>{escape(labels[r])}</td>"
            + "".join(
                f"<td class='num{' cited' if (r, c) == mark else ''}'>"
                f"{escape(str(rows[r][c]['raw'])) if c in rows[r] else ''}</td>"
                for c in cols
            )
            + "</tr>"
            for r in sorted(rows)
        ]
        inner = _table(["Line", *[headers[c] for c in cols]], body)
    else:
        inner = f"<pre class='passage'>{escape(str(passage['text']))}</pre>"
    speaker = f" · {escape(str(passage['speaker']))}" if passage["speaker"] else ""
    return (
        f"<p class='k-label'><a href='/s/p{passage['id']}'>p{passage['id']}</a> · "
        f"{escape(str(passage['kind']))}{speaker} · {escape(_locator(locator))}</p>{inner}"
    )


def _formula(fact: sqlite3.Row) -> str:
    """A derived fact's formula and inputs. Registered formulas store an object with ``inputs``;
    the year-to-date differencing formulas store a bare list of input facts or SEC rows."""
    loaded: object = json.loads(fact["inputs_json"] or "{}")
    if not loaded:
        return ""
    if isinstance(loaded, dict):
        spec = cast(dict[str, Any], loaded)
        display, given = spec.get("display"), spec.get("inputs", [])
    else:
        display, given = None, loaded
    items = [cast(dict[str, Any], i) for i in cast(list[object], given) if isinstance(i, dict)]
    lines: list[str] = []
    for i in items:
        if i.get("fact_id"):
            lines.append(
                f"<dt>{escape(str(i.get('role') or 'input'))}</dt><dd>"
                f"<a href='/s/f{i['fact_id']}'>f{i['fact_id']}</a> "
                + (
                    f"{escape(str(i.get('metric_key')))} {escape(str(i.get('period_end')))} "
                    f"<span class='mono'>{_number(i.get('value'), None)}</span>"
                    if i.get("metric_key")
                    else ""
                )
                + "</dd>"
            )
        elif i.get("accn"):  # an SEC companyfacts row: form, accession, span, value
            lines.append(
                f"<dt>{escape(str(i.get('form') or 'filing'))}</dt><dd class='mono'>"
                f"{escape(str(i['accn']))} {escape(str(i.get('start') or ''))} to "
                f"{escape(str(i.get('end') or ''))} {_number(i.get('val'), None)}</dd>"
            )
    name = escape(str(display or fact["formula_id"]))
    return f"<dt>Formula</dt><dd class='mono'>{name}</dd>" + "".join(lines)


def source(store: KernelStore, token: str) -> str:
    kind, ref = token[:1], token[1:]
    if kind not in "fpds" or not ref.isdigit():
        raise NotFoundError(token)
    ident = int(ref)
    if kind == "s":
        rows = store.series_by_id([ident])
        if not rows:
            raise NotFoundError(token)
        row = rows[0]
        shown = (
            "series_key",
            "observed_on",
            "period_end",
            "value",
            "unit",
            "currency",
            "publisher",
            "captured_at",
            "supersedes_id",
        )
        cells = [
            f"<tr><td class='k-label'>{k}</td><td class='mono'>{escape(str(row[k]))}</td></tr>"
            for k in shown
        ]
        detail = json.dumps(json.loads(row["detail_json"] or "{}"), indent=1, sort_keys=True)
        return _page(
            token,
            _mast(f"Series s{ident}", "Third-party or calculated series, not company-reported")
            + _table(["Field", "Value"], cells)
            + _section("Detail", f"<pre class='mono scroll'>{escape(detail[:20000])}</pre>"),
        )
    if kind == "d":
        docs = store.documents_by_id([ident])
        if not docs:
            raise NotFoundError(token)
        passages = store.passages(document_id=ident)
        listing = "".join(
            f"<li><a href='/s/p{p['id']}'>p{p['id']}</a> {escape(str(p['kind']))} "
            f"{escape(str(p['text'])[:120])}</li>"
            for p in passages[:200]
        )
        return _page(
            token,
            _mast(f"Document d{ident}", "Source")
            + _document_block(docs[0])
            + _section(f"Passages ({len(passages)})", f"<ul>{listing}</ul>"),
        )
    if kind == "p":
        found = store.passages(ids=[ident])
        if not found:
            raise NotFoundError(token)
        passage = found[0]
        doc = store.documents_by_id([int(passage["document_id"])])[0]
        where = json.loads(passage["locator_json"] or "{}")
        return _page(
            token,
            _mast(f"Passage p{ident}", "Source")
            + _passage_block(passage)
            + _section("Document", _document_block(doc, where)),
        )
    rows = store.facts_by_id([ident])
    if not rows:
        raise NotFoundError(token)
    fact = rows[0]
    ticker = store.ticker(int(fact["issuer_id"]))
    resolved = facts.get(store, ticker, [str(fact["metric_key"])])
    winner = next(
        (
            f
            for f in resolved.facts
            if ident in {f.fact_id, *f.rejected, *(a.fact_id for a in f.alternates)}
        ),
        None,
    )
    agreement = ""
    if winner:
        alternates = ", ".join(
            f"<a href='/s/f{a.fact_id}'>f{a.fact_id}</a> {_number(a.value, fact['unit'])}"
            for a in winner.alternates
        )
        chosen = (
            "this fact"
            if winner.fact_id == ident
            else f"<a href='/s/f{winner.fact_id}'>f{winner.fact_id}</a>"
        )
        agreement = (
            f"<dt>Resolver</dt><dd>{chosen} wins · {escape(str(winner.agreement))}"
            f"{' · alternates ' + alternates if alternates else ''}"
            f"{' · ' + escape(winner.override) if winner.override else ''}</dd>"
        )
    formula = _formula(fact)
    value = (
        _number(fact["value"], fact["unit"])
        if fact["value"] is not None
        else escape(str(fact["text_value"]))
    )
    measure = str(fact["currency"] or fact["unit"] or "")
    if fact["currency"] and fact["unit"] in calc.PROPORTIONS:
        measure = f"{fact['unit']} ({fact['currency']} basis)"  # a growth rate is not an amount
    body = _mast(f"{ticker} {fact['metric_key']}", f"Fact f{ident} · {fact['kind']}") + (
        "<dl class='kv'>"
        f"<dt>Value</dt><dd class='mono'>{value} {escape(measure)}</dd>"
        f"<dt>Period</dt><dd class='mono'>{escape(str(fact['period_type'] or ''))} "
        f"{escape(str(fact['period_start'] or '') + ' to ' if fact['period_start'] else 'ending ')}"
        f"{escape(str(fact['period_end']))}</dd>"
        f"<dt>Basis · scope</dt><dd>{escape(str(fact['basis'] or 'unknown'))} · {escape(str(fact['scope'] or 'unknown'))}</dd>"
        f"<dt>As written</dt><dd>{escape(str(fact['raw_label'] or ''))} "
        f"<span class='mono'>{escape(str(fact['raw_value_text'] or ''))}</span></dd>"
        f"<dt>Extractor</dt><dd class='mono'>{escape(str(fact['extractor'] or ''))} "
        f"{escape(str(fact['extractor_version'] or ''))}</dd>"
        f"<dt>Captured</dt><dd class='mono'>{escape(str(fact['captured_at'] or 'unknown'))}</dd>"
        f"{agreement}{formula}</dl>"
    )
    decision = _section("Owner decision", _fact_decision(store, fact))
    body += f"<div data-audit-only>{decision}</div>"  # its form stays out of the side panel
    if fact["excerpt"]:
        body += _section("Excerpt", f"<pre class='passage'>{escape(str(fact['excerpt']))}</pre>")
    locator = json.loads(fact["locator_json"] or "{}")
    if fact["passage_id"]:
        passage = store.passages(ids=[int(fact["passage_id"])])
        if passage:
            body += _section("Passage", _passage_block(passage[0], locator))
    if fact["document_id"]:
        doc = store.documents_by_id([int(fact["document_id"])])
        if doc:
            body += _section("Document", _document_block(doc[0], locator))
    return _page(token, body)


def _fact_decision(store: KernelStore, fact: sqlite3.Row) -> str:
    """The owner's pick or reject on this fact, with its reason, and the form to change it.
    Carried legacy overrides for the same metric and period are listed as records."""
    ident = int(fact["id"])
    picked, rejected = facts.owner_decisions(store, int(fact["issuer_id"]))
    note = picked.get(ident) or rejected.get(ident)
    state = (
        f"<p><span class='k-pill k-pill-warn'>{'picked' if ident in picked else 'rejected'}"
        f"</span> {escape(str(note))}</p>"
        if note
        else "<p class='k-empty'>No owner decision: the resolver policy chooses.</p>"
    )
    legacy = [
        row
        for row in store.fact_decisions(int(fact["issuer_id"]))
        if str(row["action"]).startswith("legacy_")
        and str(row["period_end"] or "")[:10] == str(fact["period_end"])[:10]
        and row["metric_key"] in (None, fact["metric_key"])
    ]
    carried = "".join(
        f"<p class='k-label'>Carried legacy override fd:{row['id']} · "
        f"{escape(str(row['action']))} · {escape(str(row['status']))} · "
        f"{escape(str(row['rationale'] or ''))}</p>"
        for row in legacy
    )
    clear = (
        "<button class='k-btn k-btn-quiet k-btn-sm' name='action' value='clear'>"
        "Clear the decision</button>"
        if note
        else ""
    )
    return (
        state
        + carried
        + f"<form class='add fact-decide' method='post' action='/fact/{ident}/override'>"
        "<textarea name='reason' rows='2' required aria-label='Reason' "
        "placeholder='Why (kept on record)'></textarea><div>"
        "<button class='k-btn k-btn-quiet k-btn-sm' name='action' value='pick'>"
        "Pick this fact</button> "
        "<button class='k-btn k-btn-quiet k-btn-sm' name='action' value='reject'>"
        f"Reject this fact</button> {clear}</div>"
        "<p class='k-label'>A pick wins its metric and period for every reader; a reject "
        "never competes. The fact itself is never changed.</p></form>"
    )


def _by(row: sqlite3.Row) -> str:
    who = str(row["decided_by"] or "owner")
    return "" if who == "owner" else f" <small class='k-label'>{escape(who)}</small>"


def _fact_decisions(store: KernelStore, issuer_id: int) -> str:
    """The issuer's fact decisions: owner picks and rejects, carried legacy rows, and the
    kernel's suspect-scale marks (``scale.scan``, labelled with who decided)."""
    rows = [r for r in store.fact_decisions(issuer_id) if r["action"] != "admit"]
    if not rows:
        return ""
    cells: list[str] = []
    for row in reversed(rows):
        loaded: object = json.loads(row["payload_json"] or "{}")
        target = cast(dict[str, Any], loaded).get("fact_id") if isinstance(loaded, dict) else None
        link = f"<a href='/s/f{target}'>f{target}</a>" if isinstance(target, int) else "—"
        cells.append(
            f"<tr><td>{escape(str(row['action']))}{_by(row)}</td><td>{link}</td>"
            f"<td class='mono'>{escape(str(row['metric_key'] or '—'))} "
            f"{escape(str(row['period_end'] or '')[:10])}</td>"
            f"<td>{escape(str(row['rationale'] or ''))}</td><td>{_pill(row['status'])}</td>"
            f"<td class='mono'>{escape(str(row['decided_at'] or '')[:10])}</td></tr>"
        )
    return _section(
        f"Fact decisions ({len(rows)})",
        _table(["Action", "Fact", "Metric", "Reason", "Status", "Decided"], cells),
    )


def _upload_form(ticker: str) -> str:
    kinds = "".join(
        f"<option value='{k}'>{escape(k.removeprefix('ir_').replace('_', ' '))}</option>"
        for k in acquire.UPLOAD_KINDS
    )
    return (
        f"<form class='inline upload' method='post' action='/c/{quote(ticker)}/upload' "
        "enctype='multipart/form-data'>"
        "<input type='file' name='document' required aria-label='Issuer document'>"
        f"<select name='kind' aria-label='Document kind'>{kinds}</select>"
        "<input type='date' name='period_end' required aria-label='Period end'>"
        "<button class='k-btn k-btn-quiet k-btn-sm'>Add the document</button></form>"
        "<p class='k-label'>For an issuer document with no fetchable link. It is stored by "
        "its hash and extracted like a fetched one.</p>"
    )


def upload_document(
    store: KernelStore, ticker: str, form: Mapping[str, str], upload: tuple[str, bytes] | None
) -> int:
    """Store and extract one uploaded issuer document; returns its document id."""
    kind = form.get("kind", "")
    period = form.get("period_end", "")
    if upload is None or not upload[1]:
        raise ValueError("choose the document first")
    if kind not in acquire.UPLOAD_KINDS:
        raise ValueError(f"unknown document kind {kind!r}")
    try:
        dt.date.fromisoformat(period)
    except ValueError:
        raise ValueError("give the period end as YYYY-MM-DD") from None
    if store.issuer_id(ticker) is None:
        raise ValueError(f"unknown issuer {ticker}")
    store.begin()
    got = acquire.local_file(
        store, ticker=ticker, name=upload[0], content=upload[1], kind=kind, period_end=period
    )
    if got.document_id is None:
        raise ValueError(f"not stored: {got.reason}")
    extract.document(store, got.document_id)
    store.commit()
    return got.document_id


def _armed(action: str, button: str, warning: str, hidden: str = "") -> str:
    """A form that asks again in the page before it posts (browser dialogs are not shown in
    every browser). The first press shows ``warning``; the second press posts (``shell_js``)."""
    return (
        f"<form class='inline' method='post' action='{escape(action)}'>"
        f"{hidden}<button class='k-btn k-btn-quiet k-btn-sm'>{escape(button)}</button>"
        f"<span class='arm k-label' role='alert' hidden>{escape(warning)} Press "
        f"{escape(button)} again to confirm. <button type='button' class='k-chip k-chip-btn' "
        "data-arm-cancel>Cancel</button></span></form>"
    )


def _scenario_rows(scenarios: dict[str, Any]) -> list[str]:
    rows: list[str] = []
    for name, scenario in scenarios.items():
        raw: object = (
            cast(dict[str, object], scenario).get("value_per_share")
            if isinstance(scenario, dict)
            else scenario
        )
        value = float(raw) if isinstance(raw, (int, float)) else None
        rows.append(
            f"<tr><td>{escape(name)}</td><td class='num'>{_number(value, 'per_share')}</td></tr>"
        )
    return rows


def _stored_valuation(store: KernelStore, issuer_id: int) -> str:
    """The newest quarter's gated artifact with a dated Valuation section (a late backfill of an
    old quarter does not replace it); a GET never computes or writes."""
    for listed in store.artifact_list(issuer_id):
        row = store.artifact_by_id(int(listed["id"]))
        body = str(row["body_md"] if row else "")
        if found := valuation.HEADING_RE.search(body):
            text = body[found.end() :].split("\n## ", 1)[0].strip()
            where = f"From the {str(listed['kind']).replace('_', ' ')} saved {str(listed['created_at'])[:10]}."
            return (
                f"<div class='prose'>{markdown(text)}</div><p class='k-label'>{escape(where)}</p>"
            )
    return _empty("No valuation is stored yet. The next readout or brief adds one.")


def _lever_rows(levers: list[dict[str, Any]]) -> list[str]:
    def shown(value: object, unit: str) -> str:
        if not isinstance(value, (int, float)):
            return "—"
        return (
            f"{value * 100:.1f}%"
            if unit == "pct"
            else f"{value:,.2f}" + ("x" if unit == "turns" else "")
        )

    return [
        f"<tr><td>{escape(str(lv.get('label')))}</td><td class='num'>{shown(lv.get('base_value'), str(lv.get('unit')))}</td>"
        f"<td class='num'>{shown(lv.get('implied_value'), str(lv.get('unit')))}</td><td>{escape(str(lv.get('status')))}</td></tr>"
        for lv in levers
    ]


_REASON = "<input name='reason' placeholder='Why the numbers changed' aria-label='Reason'>"


def _editor(ticker: str, inputs: dict[str, Any], *, open_: bool = False) -> str:
    fields = "".join(
        f"<tr><td class='mono'>{escape(k)}</td><td><input name='in:{escape(k)}' value='{escape(str(v))}' aria-label='{escape(k)}'></td></tr>"
        for k, v in sorted(inputs.items())
        if isinstance(v, (int, float, str)) and not isinstance(v, bool)
    )
    form = (
        f"<form method='post' action='/dcf/{quote(ticker)}'>"
        f"{_table(['Input', 'Value'], [fields])}"
        f"{_REASON} <button class='k-btn k-btn-quiet' name='action' value='preview'>Preview</button> "
        "<button class='k-btn k-btn-primary' name='action' value='save'>Save as a new run</button></form>"
    )
    return drawer("Supporting data", "Edit inputs", form, open_=open_)


def _seed_panel(store: KernelStore, ticker: str, preview: dict[str, Any] | None) -> str:
    """No run yet: a seeded FCFF preview (nothing saved) and the editor that starts one."""
    try:
        shown = preview or dcf.new(store, ticker, on=dt.date.today().isoformat(), preview=True)
    except dcf.DcfError as error:
        return _empty(f"No DCF stored. {error}")
    seeded = cast(dict[str, Any], shown)
    source = cast(dict[str, Any], seeded.get("source") or {})
    head = (
        f"No DCF stored. Preview of a new FCFF run (not saved), seeded from the "
        f"{source.get('facts_period_end')} reported facts and the stored price. Assumed inputs, "
        f"to check before saving: {', '.join(cast(list[str], source.get('assumed') or []))}."
    )
    scen = cast(dict[str, Any], seeded.get("scenarios") or {})
    return (
        f"<div class='prose'>{markdown(head)}</div>"
        + _table(["Scenario", "Per share"], _scenario_rows(scen))
        + _editor(ticker, cast(dict[str, Any], seeded.get("inputs") or {}), open_=True)
    )


def _signoff_form(ticker: str, run: int) -> str:
    return (
        f"<div class='dcf-tools'><form class='inline' method='post' "
        f"action='/dcf/{quote(ticker)}/signoff'><input type='hidden' name='run' value='{run}'>"
        "<input name='reason' placeholder='Why the value stands (optional)' "
        "aria-label='Why the value stands'>"
        "<button class='k-btn k-btn-primary k-btn-sm'>Sign off this value</button></form></div>"
    )


def dcf_panel(store: KernelStore, ticker: str, preview: dict[str, Any] | None = None) -> str:
    """The latest dated DCF and its editor: change yellow inputs, preview, then save a run."""
    row = dcf.latest(store, ticker)
    if row is None:
        return _seed_panel(store, ticker, preview)
    detail = json.loads(row["detail_json"] or "{}")
    source = preview if preview is not None else detail  # a preview keeps the edited inputs
    inputs = cast(dict[str, Any], source.get("inputs") or {})
    scen = cast(dict[str, Any], detail.get("scenarios") or {})
    values = _scenario_rows(scen)
    shown = ""
    if preview is not None:
        out = cast(dict[str, Any], preview.get("scenarios") or {})
        shown = _section(
            "Preview (not saved)",
            _table(
                ["Scenario", "Per share"],
                [*_scenario_rows(out)],
            ),
        )
    editor = _editor(ticker, inputs)
    review = dcf.review_state(store, row, dt.date.today().isoformat())
    signable = review.state == "unreviewed" and review.gap is not None
    head = (
        f"**Review state: {review.state.replace('_', ' ')}**. {review.why[0].upper()}{review.why[1:]}. "
        + ("Sign it off below, or with kernel dcf signoff. " if signable else "")
        + f"{detail.get('engine')} run [s:{row['id']}], dated {row['observed_on']}, assumptions set "
        f"{dcf.inputs_as_of(row)}. The DCF is the owner's model, not a reported fact."
    )
    if why := loop.dcf_review(store).get(ticker):
        head += f" Needs review since the last print: {why}."
    weights = cast(dict[str, float], detail.get("weights") or {})
    weighted = ", ".join(f"{k} {w * 100:.0f}%" for k, w in weights.items())
    levers = cast(list[dict[str, Any]], detail.get("levers") or [])
    implied = (
        _section(
            "What the price implies (reverse DCF)",
            _table(["Lever", "Model", "Implied", "Status"], _lever_rows(levers)),
        )
        if levers
        else ""
    )
    common = cast(dict[str, Any], detail.get("source") or {}).get("shared")
    tests = _dcf_tests(store, row, detail)
    return (
        f"<div class='prose'>{markdown(head)}</div>"
        + (_signoff_form(ticker, int(row["id"])) if signable else "")
        + "<p class='k-label'><a href='/dcf/assumptions'>Shared assumptions</a> (risk-free rate, "
        "equity premium, tax rate)"
        + (f": this run used version {escape(str(common['version']))}" if common else "")
        + "</p>"
        + _table(["Scenario", "Per share"], values)
        + (f"<p class='k-label'>Expected value weights: {escape(weighted)}</p>" if weighted else "")
        + implied
        + tests
        + _dcf_grade(store, ticker)
        + shown
        + editor
        + _dcf_tools(store, ticker, row, str(detail.get("engine")))
    )


def _dcf_tests(store: KernelStore, row: sqlite3.Row, detail: dict[str, Any]) -> str:
    """What to know before the value is used: the open points, the tests of the end value, the
    thesis limits a case crosses, why the value moved and the numbers the owner set."""
    ticker, engine = str(row["ticker"]), str(detail.get("engine"))
    inputs = cast(dict[str, Any], detail.get("inputs") or {})
    out = cast(dict[str, Any], detail.get("outputs") or {})
    source = cast(dict[str, Any], detail.get("source") or {})

    def line(*cells: object) -> str:
        return "<tr>" + "".join(f"<td>{_cites(str(c))}</td>" for c in cells) + "</tr>"

    parts: list[str] = []
    today = dt.date.today().isoformat()
    if points := dcf_readiness.do_not_trust(store, row, today):
        parts.append(
            _section("Do not trust yet", _table(["Point", "Why"], [line(*x) for x in points]))
        )
    if isinstance(grown := out.get("implied_g"), dict):
        held = cast(dict[str, float | None], grown)
        checks = [cast(dict[str, str], out.get(k) or {}) for k in ("implied_g_check", "fade_check")]
        rows = [
            line(c, "—" if g is None else f"{g:.1%}", *(x.get(c) or "n/a" for x in checks))
            for c, g in held.items()
        ]
        heads = ["Scenario", "Implied growth", "Against the Treasury yield", "Fade range"]
        parts.append(_section("Tests of the end value", _table(heads, rows)))
    limits = dcf_readiness.thesis_limits(ticker, engine, inputs)
    if crossed := [x for x in limits if x.crossed]:
        rows = [
            line(
                x.text,
                *(f"Year {x.crossed[c][0]}" if c in x.crossed else "—" for c in ("bear", "base")),
            )
            for x in crossed
        ]
        heads = ["Limit (quarterly; the model is yearly)", "Bear", "Base"]
        parts.append(_section("Thesis limits a case crosses", _table(heads, rows)))
    if moved := cast(dict[str, Any], detail.get("changes") or {}):
        steps = cast(list[dict[str, Any]], moved["steps"])
        rows = [line(f"Value on {moved['from_on']}", f"{moved['before']:,.2f}", moved["from_run"])]
        rows += [line(x["label"], f"{x['effect']:+,.2f}", x["why"]) for x in steps]
        rows.append(line("Value of this run", f"{moved['after']:,.2f}", ""))
        parts.append(_section("Why the value moved", _table(["Step", "Per share", "Inputs"], rows)))
    last = {str(x["key"]): x for x in cast(list[dict[str, Any]], source.get("overrides") or [])}
    if last:
        rows = [
            line(
                dcf_changes.words(ticker, engine, key, inputs),
                dcf_changes.figure(engine, key, x["from"]),
                dcf_changes.figure(engine, key, x["to"]),
                f"{x['at']}, {x['actor']}",
                x["reason"] or "No reason is stored",
            )
            for key, x in sorted(last.items())
        ]
        heads = ["Input", "Before", "Set to", "When, by whom", "Reason"]
        parts.append(_section("Numbers the owner set", _table(heads, rows)))
    return "".join(parts)


def _dcf_grade(store: KernelStore, ticker: str) -> str:
    """The latest grade of the workbook by the independent judge, and what it found."""
    held = dcf_judge.standing(store, ticker)
    if held is None:
        return _section("Workbook grade", _empty("No independent grade is stored."))
    body = _grade_body(held)
    if held.earlier is not None:
        note = "The latest check above gives no grade of this DCF. The last completed grade was:"
        body += f"<div class='prose'>{markdown(note)}</div>{_grade_body(held.earlier)}"
    return _section("Workbook grade", body)


def _grade_body(held: dcf_judge.Standing) -> str:
    grade, state = held.detail, held.result.replace("_", " ")
    lead = f"**{state.capitalize()}**" if held.valid else f"**Out of date** (it was {state})"
    head = f"{lead}: {held.words}. Reason: {grade['reason']}. Judge: {grade['judge_model']}."
    parts = [f"<div class='prose'>{markdown(head)}</div>"]
    if scores := cast(dict[str, float], grade["scores"]):
        rows = [
            f"<tr><td>{escape(k.replace('_', ' ').capitalize())}</td><td>{v:g}</td></tr>"
            for k, v in scores.items()
        ]
        parts.append(_table(["Dimension", "Score of 5"], rows))
    accepted = {int(a["finding"]): a for a in cast(list[dict[str, Any]], grade["accepted"])}
    still_open = {n for n, _ in dcf_judge.open_findings(grade)}
    listed: list[str] = []
    for n, x in enumerate(cast(list[dict[str, Any]], grade["findings"]), 1):
        if n not in still_open and n not in accepted:
            continue
        status = "Open"
        if n in accepted:
            status = f"Accepted on {accepted[n]['on']}: {accepted[n]['reason']}"
        cells = (n, x["severity"], x["cell"], x["defect"], x["effect"], status)
        listed.append("<tr>" + "".join(f"<td>{_cites(str(c))}</td>" for c in cells) + "</tr>")
    if listed:
        heads = ["No.", "Severity", "Cell", "Defect", "Effect", "Status"]
        parts.append(_table(heads, listed))
    return "".join(parts)


def _dcf_tools(store: KernelStore, ticker: str, row: sqlite3.Row, engine: str) -> str:
    """Legacy's workbook actions: download, upload an edited copy, push to and pull from the
    Google Sheet, rebuild after a print and the assumption pass (both shown for review)."""
    base = f"/dcf/{quote(ticker)}"
    download = (
        f"<a class='k-btn k-btn-quiet k-btn-sm' href='/dcf/{quote(ticker)}/workbook' download>"
        "Download workbook</a>"
    )
    if engine == "legacy_value":
        return (
            f"<div class='dcf-tools'>{download}<span class='k-label'>A carried legacy value: "
            "no model to edit, upload or rebuild.</span></div>"
        )
    upload = (
        f"<form class='inline' method='post' action='{base}/import' enctype='multipart/form-data'>"
        "<input type='file' name='workbook' accept='.xlsx' required aria-label='Edited workbook'>"
        f"{_REASON}"
        "<button class='k-btn k-btn-quiet k-btn-sm'>Upload and revalue</button></form>"
    )
    sync_state = dcf_sheets.sheet_status(store, ticker)
    sheet = sync_state["sheet_id"]
    if sheet:
        behind_pill = (
            " <span class='k-pill k-pill-warn'>Sheet behind</span>"
            if sync_state["status"] == "behind"
            else ""
        )
        sheets = (
            "<a class='k-btn k-btn-quiet k-btn-sm' "
            f"href='https://docs.google.com/spreadsheets/d/{quote(sheet)}/edit' target='_blank' "
            "rel='noopener noreferrer'>Open the Sheet</a>"
            + behind_pill
            + f"<form class='inline' method='post' action='{base}/pull'>"
            f"{_REASON}<button class='k-btn k-btn-quiet k-btn-sm'>Pull edits from the Sheet</button></form>"
            + _armed(
                f"{base}/push",
                "Push to the Sheet",
                "This replaces the Sheet's contents with the newest run. If the Sheet was "
                "edited since the last push or pull, the push stops and asks you to pull first.",
            )
        )
    else:
        sheets = (
            f"<form class='inline' method='post' action='{base}/push'>"
            "<input name='share_with' type='email' placeholder='Share with (optional)' "
            "aria-label='Google account to share the new Sheet with'>"
            "<button class='k-btn k-btn-quiet k-btn-sm'>Create the Google Sheet</button></form>"
        )
    refresh = (  # every engine but legacy_value rebuilds
        f"<form class='inline' method='post' action='{base}/rebuild'>"
        "<button class='k-btn k-btn-quiet k-btn-sm' name='action' value='preview'>"
        "Rebuild from the latest print</button></form>"
    ) + (
        f"<form class='inline' method='post' action='{base}/assume'>"
        "<button class='k-btn k-btn-quiet k-btn-sm'>Propose assumptions (about a minute)"
        "</button></form>"
        if dcf_assume.covers(engine)
        else ""
    )
    return (
        f"<div class='dcf-tools'>{download}{upload}</div><div class='dcf-tools'>{sheets}</div>"
        + f"<div class='dcf-tools'>{refresh}</div>"
        + "<p class='k-label'>Rebuild and the assumption pass show a preview; nothing is saved "
        "until you press Save.</p>"
    )


def sheet_edited_page(ticker: str, reason: str) -> str:
    """The push stopped because the owner edited the Sheet: pull those edits, or overwrite."""
    base = f"/dcf/{quote(ticker)}"
    return _page(
        f"{ticker} Sheet edited",
        _mast(f"{ticker} DCF", "Push stopped") + f"<p>{escape(reason)}</p><div class='dcf-tools'>"
        f"<form class='inline' method='post' action='{base}/pull'>"
        f"{_REASON}<button class='k-btn k-btn-primary k-btn-sm'>Pull edits from the Sheet</button></form>"
        + _armed(
            f"{base}/push",
            "Overwrite the Sheet's edits",
            "The Sheet's current contents are replaced; Google's version history still has them.",
            "<input type='hidden' name='overwrite' value='1'>",
        )
        + f"</div><p><a href='/c/{quote(ticker)}'>Back to {escape(ticker)}</a></p>",
    )


def sheet_gone_page(ticker: str, reason: str) -> str:
    """The push stopped because the Sheet is in the trash or gone: restore it, or make another."""
    return _page(
        f"{ticker} Sheet missing",
        _mast(f"{ticker} DCF", "Push stopped")
        + f"<p>{escape(reason)}</p><div class='dcf-tools'>"
        + _armed(
            f"/dcf/{quote(ticker)}/push",
            "Make a new Sheet",
            "The newest run goes to a new Sheet, and this page links to that one from now on. "
            "Edits left in the old Sheet are not read.",
            "<input type='hidden' name='overwrite' value='1'>",
        )
        + f"</div><p><a href='/c/{quote(ticker)}'>Back to {escape(ticker)}</a></p>",
    )


def _ratio(value: object) -> str:
    return f"{value * 100:+.1f}%" if isinstance(value, (int, float)) else "—"


def _source_lines(source: dict[str, Any]) -> str:
    refreshed = cast(dict[str, object], source.get("refreshed") or {})
    kept = cast(list[str], source.get("kept") or [])
    lines = [
        (
            f"From the {source['facts_period_end']} reported facts; "
            if source.get("facts_period_end")
            else "From the stored price; "
        )
        + f"assumptions set {source.get('inputs_as_of')} are kept.",
        "Refreshed: " + (", ".join(f"{k} {v}" for k, v in refreshed.items()) or "nothing") + ".",
        f"Kept: {', '.join(kept) or 'nothing'}.",
        *(f"Not refreshed: {n}." for n in cast(list[str], source.get("not_refreshed") or [])),
        *(f"Check: {n}." for n in cast(list[str], source.get("sbc_check") or [])),
        *(
            f"Check: {source[k]}."
            for k in (
                *("basis_check", "amortization_check", "debt_check", "lease_check"),
                "funding_check",
            )
            if source.get(k)
        ),
    ]
    return "<div class='prose'>" + "".join(f"<p>{_cites(x)}</p>" for x in lines) + "</div>"


_SHARED_LABELS = {
    "risk_free_rate": "Risk-free rate",
    "equity_risk_premium": "Equity risk premium",
    "tax_rate": "Tax rate",
}


def _drifted(drift: Mapping[str, Any]) -> str:
    """What a reader must know of a run that today's engine values otherwise."""
    cases = ", ".join(
        f"{case} {was:.2f} stored, " + ("no value today" if now is None else f"{now:.2f} today")
        for case, (was, now) in drift["moved"].items()
    )
    return f" Older engine: {cases}."


def shared_page(store: KernelStore, preview: Sequence[dict[str, Any]] | None = None) -> str:
    """The shared DCF assumptions every model starts from: the current set with a form for a
    new version, its history, and a re-price of every model (a preview first, then Save)."""
    current = dcf.shared(store)
    values = cast(dict[str, float], current["values"]) if current else {}
    fields = "".join(
        f"<label class='k-label'>{escape(label)} (%) <input name='{key}' type='number' "
        f"step='0.01' min='0' max='99.99' required value='{values[key] * 100:.2f}'></label> "
        if key in values
        else f"<label class='k-label'>{escape(label)} (%) <input name='{key}' type='number' "
        "step='0.01' min='0' max='99.99' required></label> "
        for key, label in _SHARED_LABELS.items()
    )
    form = (
        "<form method='post' action='/dcf/assumptions'>"
        f"{fields}<input name='note' placeholder='Why (optional)' aria-label='Why'> "
        "<button class='k-btn k-btn-primary' name='action' value='set'>Save a new version"
        "</button></form>"
    )
    history = [
        f"<tr><td class='num'>{h['version']}</td><td class='num'>{escape(str(h['set_on']))}</td>"
        + "".join(
            f"<td class='num'>{float(h['values'][k]) * 100:.2f}%</td>" for k in _SHARED_LABELS
        )
        + f"<td>{escape(str(h.get('note') or ''))}</td></tr>"
        for h in reversed(dcf.shared_history(store))
    ]
    head = (
        f"Version {current['version']}, set {current['set_on']}. A new DCF starts from these "
        "values; a model keeps its own until it is re-priced or edited."
        if current
        else "No shared set is stored yet."
    )
    rate_check = current.get("rate_check") if current else None
    rate_banner = (
        f"<p class='k-note'><span class='k-pill k-pill-warn'>Rate check</span> "
        f"{escape(str(rate_check))}</p>"
        if rate_check
        else ""
    )
    reprice = (
        "<form method='post' action='/dcf/assumptions'><button class='k-btn k-btn-quiet' "
        "name='action' value='preview'>Preview re-pricing every model</button></form>"
    )
    if preview is not None:
        moved = [p for p in preview if p["status"] == "preview"]
        rows = [
            f"<tr><td class='mono'>{escape(str(p['ticker']))}</td><td>{escape(str(p['engine']))}</td>"
            f"<td>{escape(str(p['status']).replace('_', ' '))}</td>"
            f"<td class='num'>{_number(p.get('before'), 'per_share')}</td>"
            f"<td class='num'>{_number(p.get('after'), 'per_share')}</td>"
            f"<td>{escape(', '.join(cast(dict[str, Any], p.get('moved') or {})))}"
            f"{escape(' ' + str(p['why'])) if p.get('why') else ''}"
            f"{escape(_drifted(p['engine_drift'])) if p.get('engine_drift') else ''}</td></tr>"
            for p in preview
        ]
        reprice = _table(["Ticker", "Model", "Status", "Before", "After", "Moved"], rows) + (
            "<form method='post' action='/dcf/assumptions'><button class='k-btn k-btn-primary' "
            f"name='action' value='save'>Save {len(moved)} new runs</button></form>"
            if moved
            else _empty("No model moves.")
        )
    return _page(
        "Shared DCF assumptions",
        _mast("Shared DCF assumptions", "Valuation")
        + f"<p>{escape(head)}</p>"
        + rate_banner
        + form
        + _section(
            "History",
            _table(["Version", "Set", *_SHARED_LABELS.values(), "Note"], history)
            if history
            else _empty("No version yet."),
        )
        + _section("Re-price every model", reprice),
    )


def shared_post(store: KernelStore, form: Mapping[str, str]) -> list[dict[str, Any]] | None:
    """One action from the shared-assumptions page; the preview lines, or None when done."""
    day = dt.date.today().isoformat()
    action = form.get("action", "")
    if action == "set":
        try:
            values = {k: float(form.get(k, "")) / 100 for k in _SHARED_LABELS}
        except ValueError:
            raise ValueError("enter each rate as a percent, for example 4.3") from None
        store.begin()
        dcf.set_shared(store, values, on=day, note=form.get("note") or None)
        store.commit()
        return None
    if action not in {"preview", "save"}:
        raise ValueError(f"unknown action {action!r}")
    store.begin()
    lines = dcf.reprice_all(store, on=day, save_runs=action == "save")
    store.commit()
    return lines if action == "preview" else None


def rebuild_page(ticker: str, preview: dict[str, Any]) -> str:
    """``dcf rebuild`` as a preview with a Save button (the full refresh after a print)."""
    source = cast(dict[str, Any], preview.get("source") or {})
    check = cast(list[dict[str, Any]], source.get("consensus_check") or [])
    checked = (
        _section(
            "Model revenue against consensus (compared, never forced)",
            _table(
                ["Forecast year", "Consensus", "Model over consensus"],
                [
                    f"<tr><td class='num'>{c.get('year')}</td><td>{_cites(str(c.get('consensus')))}</td>"
                    f"<td class='num'>{_ratio(c.get('model_over_consensus'))}</td></tr>"
                    for c in check
                ],
            ),
        )
        if check
        else ""
    )
    save = (
        f"<form method='post' action='/dcf/{quote(ticker)}/rebuild'>"
        "<button class='k-btn k-btn-primary' name='action' value='save'>Save as a new run</button> "
        f"<a class='k-btn k-btn-quiet' href='/c/{quote(ticker)}'>Back</a></form>"
    )
    scen = cast(dict[str, Any], preview.get("scenarios") or {})
    return _page(
        f"{ticker} DCF rebuild",
        _mast(f"{ticker} DCF rebuild", "Preview (not saved)")
        + _source_lines(source)
        + _table(["Scenario", "Per share"], _scenario_rows(scen))
        + checked
        + save,
    )


_PROSE_TITLES = {
    "narrative": "The story",
    "reasoning": "Key judgments",
    "consensus_comparison": "Against consensus",
}


def _failures(found: object) -> str:
    items = cast(list[dict[str, object]], found if isinstance(found, list) else [])
    return "; ".join(f"{f.get('figure', '')} {f.get('reason', '')}".strip() for f in items)


def _why(record: object) -> str:
    """One driver's record (``dcf_assume`` ``why``): class, confidence and its three texts,
    or the gate failures that withheld them."""
    if not isinstance(record, dict):
        return "<span class='k-label'>no record</span>"
    rec = cast(dict[str, object], record)
    head = (
        f"<span class='k-chip'>{escape(str(rec.get('anchor_class', '')))}</span> "
        f"<span class='k-label'>{escape(str(rec.get('confidence', '')))} confidence</span>"
    )
    if "withheld" in rec:
        return (
            head
            + f"<br><small class='k-label'>Withheld: {escape(_failures(rec['withheld']))}</small>"
        )
    texts = (("anchor", "Anchor"), ("counter_argument", "Against"), ("observable", "Watch"))
    return head + "".join(
        f"<br><small><b>{label}:</b> {_cites(str(rec.get(k, '')))}</small>" for k, label in texts
    )


def _rounded(value: str) -> str:
    """A proposed number as shown (the saved edit keeps every digit)."""
    try:
        return str(round(float(value), 6))
    except ValueError:
        return value


def _record_of(key: str, why: Mapping[str, object]) -> str:
    """The record that covers an input: its own, or in a driver model the lever's, which covers
    every case and year of it."""
    lever = key.split(":")[1] if ":" in key else key
    return lever if key not in why and lever in why else key


def _proposed_rows(
    changes: Mapping[str, str], why: Mapping[str, object], inputs: Mapping[str, object]
) -> list[str]:
    """Each proposed edit next to the model's, with its record once below the inputs it covers."""
    rows: list[str] = []
    order = sorted(changes, key=lambda k: (_record_of(k, why), k))
    for record, keys in groupby(order, key=lambda k: _record_of(k, why)):
        rows += [
            f"<tr><td class='mono'>{escape(k)}</td>"
            f"<td class='num'>{escape(str(inputs.get(k, '—')))}</td>"
            f"<td class='num'>{escape(_rounded(changes[k]))}</td></tr>"
            for k in keys
        ]
        rows.append(f"<tr class='why'><td colspan='3'>{_why(why.get(record))}</td></tr>")
    return rows


def _conflict_rows(conflicts: Mapping[str, Mapping[str, object]]) -> list[str]:
    return [
        f"<tr><td class='mono'>{escape(k)}</td><td class='num'>{escape(str(c.get('owner')))}</td>"
        f"<td class='num'>{escape(_rounded(str(c.get('proposed'))))}</td><td>"
        + (
            f"<small class='k-label'>Withheld: {escape(_failures(c['withheld']))}</small>"
            if "withheld" in c
            else _cites(str(c.get("conflict") or "No reason given."))
        )
        + "</td></tr>"
        for k, c in sorted(conflicts.items())
    ]


def assume_page(store: KernelStore, ticker: str, proposal: dict[str, Any]) -> str:
    """The assumption pass for review: each proposed edit next to the model's with its record,
    the gated prose, what was withheld or refused, and Save. Save sends the reviewed proposal
    to ``dcf_assume.save``, which checks it again; a proposal with issues cannot be saved."""
    row = dcf.latest(store, ticker)
    detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}") if row else {})
    inputs = cast(dict[str, Any], detail.get("inputs") or {})
    changes = cast(dict[str, str], proposal.get("changes") or {})
    why = cast(dict[str, object], proposal.get("why") or {})
    prose = cast(dict[str, object], proposal.get("prose") or {})
    withheld = cast(dict[str, object], proposal.get("withheld") or {})
    issues = cast(list[object], proposal.get("record_issues") or [])
    refused = cast(dict[str, object], proposal.get("refused") or {})
    valued = cast(dict[str, object], proposal.get("preview") or {})
    rows = _proposed_rows(changes, why, inputs)
    conflicts = cast(dict[str, dict[str, object]], proposal.get("conflicts") or {})
    unproposed = cast(list[str], proposal.get("unproposed") or [])
    values = [
        f"<tr><td>{escape(k)}</td><td class='num'>"
        f"{_number(v, 'per_share') if isinstance(v, (int, float)) else escape(str(v))}</td></tr>"
        for k, v in valued.items()
    ]
    told = "".join(
        _section(title, f"<div class='prose'><p>{_cites(str(prose[k]))}</p></div>")
        for k, title in _PROSE_TITLES.items()
        if k in prose
    )
    held = [
        f"<li>{escape(_PROSE_TITLES.get(k, k))}: {escape(_failures(v))}</li>"
        for k, v in withheld.items()
    ]
    save = (
        f"<form method='post' action='/dcf/{quote(ticker)}/assume'>"
        "<input type='hidden' name='action' value='save'>"
        f"<input type='hidden' name='proposal' value='{escape(json.dumps(proposal))}'>"
        "<button class='k-btn k-btn-primary'>Save as a new run</button> "
        f"<a class='k-btn k-btn-quiet' href='/c/{quote(ticker)}'>Back</a></form>"
        if not issues and changes
        else f"<p><a class='k-btn k-btn-quiet' href='/c/{quote(ticker)}'>Back</a></p>"
    )
    return _page(
        f"{ticker} DCF assumptions",
        _mast(f"{ticker} DCF assumptions", "Proposal (not saved)")
        + f"<p class='k-label'>{escape(str(proposal.get('label') or ''))} · from "
        f"{_cites(str(proposal.get('from_run') or ''))} · {escape(str(proposal.get('model') or ''))}</p>"
        + (
            _section(
                "Cannot be saved",
                "<ul>" + "".join(f"<li>{escape(str(i))}</li>" for i in issues) + "</ul>"
                "<p class='k-label'>Run the pass again, or edit the inputs on the company page.</p>",
            )
            if issues
            else ""
        )
        + (
            _table(["Input", "Model", "Proposed"], rows)
            if rows
            else _empty("The pass proposes no change.")
        )
        + (
            f"<p class='k-label'>Refused (out of range, never clipped): "
            f"{escape(', '.join(f'{k} {v}' for k, v in sorted(refused.items())))}</p>"
            if refused
            else ""
        )
        + (
            f"<p class='k-label'>No evidence, so the current value stays: "
            f"{escape(', '.join(sorted(unproposed)))}</p>"
            if unproposed
            else ""
        )
        + (
            _section(
                "Disagrees with a number you set",
                _table(["Input", "Yours", "Proposed", "Reason"], _conflict_rows(conflicts))
                + "<p class='k-label'>Your number stays in the model.</p>",
            )
            if conflicts
            else ""
        )
        + told
        + (
            _section("Withheld by the citation gate", "<ul>" + "".join(held) + "</ul>")
            if held
            else ""
        )
        + (
            _section("Value with the proposal", _table(["Scenario", "Per share"], values))
            if values
            else ""
        )
        + save,
    )


PORTFOLIO_SCOPE = "PORTFOLIO"  # ask.PORTFOLIO; the reader does not import ask


def _weight(row: sqlite3.Row) -> str:
    return f"{float(row['value']) * 100:.1f}% [s:{row['id']}]"


def holding_link(ticker: str) -> str:
    """A holding's name, linked to its company page; cash and currency rows have no page."""
    if ticker in risk.CASH:
        return f"<span class='mono'>{escape(ticker)}</span>"
    return f"<a class='mono' href='/c/{quote(ticker)}'>{escape(ticker)}</a>"


def _rebuilt_note(detail: Mapping[str, Any]) -> str:
    """Why a posture reading is the kernel's own rebuild and not the tracker's."""
    if detail.get("basis") != "holdings_reconstructed_fallback":
        return ""
    codes = ", ".join(detail.get("tracker_reason_codes") or []) or "no reason given"
    return (
        f"rebuilt from holdings, {detail.get('window_start')} to {detail.get('window_end')}; "
        f"tracker unavailable: {codes}"
    )


def portfolio_page(store: KernelStore) -> str:
    """Weights, zones and posture as ratios (never market values), the chip and the cash band."""
    day = dt.date.today()
    held = portfolio.book(store, day.isoformat())
    rows = [
        f"<tr><td>{holding_link(t)}</td>"
        f"<td class='num'>{_cites(_weight(w))}</td>"
        f"<td>{escape(portfolio.zone(float(w['value']))[0].replace('_', ' '))}</td></tr>"
        for t, w in sorted(held["weights"].items(), key=lambda kv: -float(kv[1]["value"]))
    ]
    posture = [
        f"<tr><td>{escape(portfolio.posture_label(str(k)))}"
        + (f" <span class='k-label'>{escape(note)}</span>" if note else "")
        + "</td><td class='num'>"
        + (
            _cites(f"{_number(float(r['value']), r['unit'])} [s:{r['id']}]")
            if r["value"] is not None
            else escape("unavailable: " + ", ".join(detail.get("reason_codes", [])))
        )
        + "</td></tr>"
        for k, r in held["posture"].items()
        for detail in [cast(dict[str, Any], json.loads(r["detail_json"] or "{}"))]
        for note in [_rebuilt_note(detail)]
    ]
    limits = [
        f"<li>{escape(str(r['body']))} <span class='k-label'>"
        f"{escape(str(json.loads(r['detail_json'] or '{}').get('category') or ''))}</span></li>"
        for r in store.journal(status="open")
        if r["kind"] == "constraint"
    ]
    need = portfolio.cash_need(today=day)
    band = f"{need['band'] or 'unknown'}" + (
        f" ({', '.join(need.get('reasons', []))})" if need.get("reasons") else ""
    )
    return _page(
        "Portfolio",
        _mast("Portfolio", f"weights as of {held['as_of'] or 'none'}")
        + f"<p><span class='k-chip'>{escape(portfolio.chip(store, day.isoformat()))}</span> "
        f"<span class='k-chip'>Capacity / liquidity: cash need {escape(band)}</span></p>"
        + _section(
            "Weights",
            _table(["Name", "Weight", "Zone"], rows) if rows else _empty("No weights stored."),
        )
        + _section(
            "Posture",
            _table(["Reading", "Value"], posture) if posture else _empty("No posture stored."),
        )
        + _section("Business factors", _book_factors(store))
        + _section("ETF look-through", _etfs(store, sorted(held["weights"])))
        + _section(
            "Affirmed limits",
            f"<ul>{''.join(limits)}</ul>" if limits else _empty("No affirmed owner limits stored."),
        )
        + _section("Ask about the book", _ask_form(PORTFOLIO_SCOPE)),
    )


def _what_if(
    store: KernelStore, ticker: str, raw_weight: str, day: str, funding: str = "new_cash"
) -> str:
    try:
        w = risk.what_if(store, ticker, float(raw_weight) / 100, day, funding)
    except ValueError as error:
        return _empty(str(error))

    def tilt(value: float | None) -> str:
        return "—" if value is None else f"{value:+.2f}"

    delta = w.get("sharpe_delta_bps")
    pairs = (
        (
            "Growth tilt",
            f"{tilt(w['tilt_before'])} → {tilt(w['tilt_after'])} "
            f"(the name {tilt(w['tilt_candidate'])})",
        ),
        ("Top correlations", ", ".join(f"{t} {c:+.2f}" for t, c in w.get("top_correlations", []))),
        (
            "Business-factor shifts",
            ", ".join(f"{f} {d:+.3f}" for f, d in w.get("factor_shifts", [])),
        ),
        (
            "Sector mix after",
            ", ".join(
                f"{k} {v * 100:.0f}%"
                for k, v in sorted(
                    cast(dict[str, float], w["sector_mix_after"] or {}).items(),
                    key=lambda kv: -kv[1],
                )[:6]
            ),
        ),
        ("Funding", w["funding"]),
        ("Limits", "; ".join(w["degraded"]) or "none"),
    )
    fit = w["fit"]
    table = _grid(
        ["Fit factor", "Multiplier", "Basis"],
        [
            [escape(f["label"]), f"#{f['multiplier']:.2f}", escape(f["detail"])]
            for f in fit["factors"]
        ],
    )
    trend = f", correlation {fit['corr_trend']}" if fit["corr_trend"] else ""
    partial = ", partial" if fit["partial"] else ""
    after = f"after, from {_pct(w.get('vol_before_pct'), False)}"
    strip = (
        ("Resulting weight", _pct(w["resulting_pct"], False), w["zone"].replace("_", " ")),
        ("Volatility", _pct(w.get("vol_after_pct"), False), after),
        ("Sharpe change", f"{delta:+.0f} bps" if delta is not None else "—", ""),
        ("Portfolio fit", f"{fit['fit']:.2f}", f"{fit['tone']}{partial}{trend}"),
    )
    return (
        "<dl class='strip' aria-label='What-if result'>"
        + "".join(reader_v4.tile(k, escape(v), escape(note)) for k, v, note in strip)
        + "</dl><dl class='kv'>"
        + "".join(f"<dt>{escape(k)}</dt><dd>{escape(v or '—')}</dd>" for k, v in pairs)
        + "</dl>"
        + table
    )


def risk_page(store: KernelStore, root: Path, query: dict[str, str]) -> str:
    """Positioning and risk (ratios only)."""
    html = risk_view.render(
        store,
        root,
        query,
        page=functools.partial(_page, active="risk"),
        mast=_mast,
        holding_link=holding_link,
        cites=_cites,
        what_if_block=_what_if,
    )
    return html.replace(_RISK_SCRIPT, "")


def explorer_page(store: KernelStore, root: Path, query: Mapping[str, str]) -> str:
    body = reader_v4.explorer(store, root, query.get("q", ""), query.get("list", ""))
    return _page("Explorer", body, active="explorer", fluid=True)


def library_page(store: KernelStore, root: Path) -> str:
    return _page("Library", reader_v4.library(store, root), active="library", fluid=True)


def trust_page(store: KernelStore, root: Path) -> str:
    waiting = {name: len(rows) for name, rows in queues(store)._asdict().items()}
    return _page("Trust", reader_v4.trust(store, root, waiting), active="trust", fluid=True)


# Answers one question (ticker, question, follow-up conversation id or None) and returns its
# conversation id; __main__ wires the LLM writer. A follow-up keeps the conversation's scope.
Asker = Callable[[KernelStore, str, str, int | None], int | None]


@dataclass(frozen=True)
class Tools:
    """Calls the reader makes outside its database, wired by ``kernel serve``; tests pass
    fakes. A control whose tool is missing refuses with a reason."""

    ask: Asker | None = None
    # Sheets: (store, ticker, share_with, overwrite the owner's Sheet edits)
    push: Callable[[KernelStore, str, str | None, bool], dict[str, Any]] | None = None
    pull: Callable[[KernelStore, str, str | None], object] | None = None  # why they changed
    assume: Callable[[KernelStore, str], dict[str, Any]] | None = None  # one LLM call


def _ask_form(ticker: str | None) -> str:
    return (
        "<form class='add' method='post' action='/a'>"
        f"<input name='ticker' placeholder='Ticker or PORTFOLIO' value='{escape(ticker or '')}' required aria-label='Ticker or PORTFOLIO'>"
        "<textarea name='question' required placeholder='Question' aria-label='Question'></textarea>"
        "<button class='k-btn k-btn-primary'>Ask (about a minute)</button></form>"
    )


def ask_history(store: KernelStore, conversation_id: int | None = None) -> str:
    if conversation_id is None:
        rows = [
            f"<tr><td class='mono'>{escape(str(c['scope'] or ''))}</td>"
            f"<td><a href='/a/{c['id']}'>{escape(str(c['question'] or '(no question)'))}</a></td>"
            f"<td class='num'>{escape(str(c['started_at'])[:16])}</td></tr>"
            for c in store.conversations()
        ]
        inner = _table(["Scope", "Question", "Asked"], rows) if rows else _empty("No question yet.")
        return _page("Ask history", _mast("Ask history", "Ask") + _ask_form(None) + inner)
    messages = store.messages(conversation_id)
    if not messages:
        raise NotFoundError(str(conversation_id))
    scope = next(
        (str(c["scope"] or "") for c in store.conversations() if c["id"] == conversation_id), ""
    )
    body = "".join(
        f"<div class='k-well'><p class='k-label'>{escape(str(m['role']))}</p>"
        f"<div class='prose'>{markdown(str(m['body']))}</div></div>"
        for m in messages
    )
    more = (
        "<form class='add ask-more' method='post' action='/a'>"
        f"<input type='hidden' name='conversation' value='{conversation_id}'>"
        "<textarea name='question' required placeholder='Follow-up question' "
        "aria-label='Follow-up question'></textarea>"
        "<button class='k-btn k-btn-primary'>Ask a follow-up (about a minute)</button></form>"
    )
    meta = f"Ask · {scope}" if scope else "Ask"
    return _page(
        "Ask",
        _mast(f"Conversation {conversation_id}", meta)
        + body
        + _section(f"Follow up ({scope or 'same scope'})", more),
    )


def ask_or_report(store: KernelStore, ident: int | None, root: Path) -> str:
    """``/a/<id>``: the conversation with that id. A report's own address is ``/r/<id>``; one
    asked for here is shown when no conversation holds the number."""
    if ident is not None and not store.messages(ident) and store.artifact_by_id(ident):
        return artifact_page(store, ident, root)
    return ask_history(store, ident)


def move_listed(store: KernelStore, form: Mapping[str, str]) -> None:
    """Move a name between the evaluation list and the watchlist, with its note, in one step: it
    is never on both lists or on neither."""
    source, target = form.get("from", ""), form.get("to", "")
    if {source, target} != set(roster.LISTS):
        raise ValueError(f"move a name between {' and '.join(roster.LISTS)}")
    symbol = form.get("ticker", "").strip().upper()
    listed = {str(r["ticker"]): r for r in store.owner_list(source)}
    if symbol not in listed:
        raise ValueError(f"{symbol or 'the name'} is not on the {source} list")
    already = {str(r["ticker"]): r for r in store.owner_list(target)}
    notes = [str(r["note"]) for r in (listed[symbol], already.get(symbol)) if r and r["note"]]
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    store.begin()
    store.remove_from_list(target, symbol)
    store.remove_from_list(source, symbol)
    if not store.add_to_list(
        target, symbol, added_at=stamp, note=" · ".join(dict.fromkeys(notes)) or None
    ):
        raise ValueError(f"{symbol} could not be moved")  # the caller rolls back
    store.commit()


# --- background jobs --------------------------------------------------------------------------


# One long LLM call: it returns the reader path that shows the answer, or the page itself.
Work = Callable[[KernelStore], str]
JOB_SECONDS = 3600.0  # how long a finished job is kept


@dataclass
class _Job:
    title: str
    back: str  # where the page of a failed job leads
    shown: str = ""  # what the work returned
    error: str = ""
    ended: float | None = None  # ``time.monotonic``; None while it runs


_JOBS: dict[str, _Job] = {}  # in memory only: a restart of the reader forgets them
_JOBS_LOCK = threading.Lock()


def start_job(db: Path, title: str, back: str, work: Work) -> str:
    """Run ``work`` on its own thread and its own database connection; the job's page."""
    ident, job = uuid4().hex, _Job(title, back)

    def run() -> None:
        shown = error = ""
        try:
            store = KernelStore.open(db)
            try:
                shown = work(store)
            finally:
                store.close()
        except ValueError as refused:
            error = str(refused) or "refused"
        except Exception as failure:  # the page gets its kind only
            error = f"The call failed ({type(failure).__name__})."
        with _JOBS_LOCK:
            job.shown, job.error, job.ended = shown, error, time.monotonic()

    with _JOBS_LOCK:
        oldest = time.monotonic() - JOB_SECONDS
        for key in [k for k, j in _JOBS.items() if j.ended is not None and j.ended < oldest]:
            del _JOBS[key]
        _JOBS[ident] = job
    threading.Thread(target=run, daemon=True).start()
    return f"/jobs/{ident}"


def job_page(job: _Job) -> str:
    """The page a finished job made, why it failed, or a status that loads itself again."""
    if job.shown:
        return job.shown
    if job.error:
        said = f"<p>{escape(job.error)}</p><p>{_anchor(job.back, 'Back')}</p>"
        return _page(job.title, _mast("Not done", job.title) + said)
    said = "<p role='status'>Running, about a minute. The answer opens here when it is ready.</p>"
    return _page(job.title, _mast(job.title, "Running") + said, refresh=True)


# --- server ----------------------------------------------------------------------------------


_FORM_LIMIT = 256_000  # a reviewed driver-model proposal comes back whole
_UPLOAD_LIMIT = 25_000_000  # an edited workbook
_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _multipart(
    content_type: str, raw: bytes
) -> tuple[dict[str, str], dict[str, tuple[str, bytes]]]:
    """A ``multipart/form-data`` body: its text fields, and its files as (name, bytes)."""
    head = f"Content-Type: {content_type}\r\n\r\n".encode()
    message = BytesParser(policy=HTTP).parsebytes(head + raw)
    if not message.is_multipart():
        raise ValueError("not a multipart form")
    form: dict[str, str] = {}
    files: dict[str, tuple[str, bytes]] = {}
    for part in message.iter_parts():
        name = str(part.get_param("name", header="content-disposition") or "")
        payload = part.get_payload(decode=True)
        data = payload if isinstance(payload, bytes) else b""
        filename = part.get_filename()
        if filename is not None:
            files[name] = (filename, data)
        elif name:
            form[name] = data.decode("utf-8", "replace")
    return form, files


def workbook(store: KernelStore, ticker: str) -> tuple[str, bytes]:
    """The latest run's live workbook as (file name, bytes); nothing is stored."""
    row = dcf.latest(store, ticker)
    if row is None:
        raise NotFoundError(f"no DCF for {ticker}")
    name = f"{ticker}_dcf_s{row['id']}_{row['observed_on']}.xlsx"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        return name, dcf.export_sheet(row, Path(tmp) / name, store).read_bytes()


def import_workbook(
    store: KernelStore, ticker: str, filename: str, data: bytes, reason: str | None = None
) -> object:
    """Save the edits of an uploaded workbook as a new run, once it names ``ticker``."""
    from openpyxl import load_workbook

    safe = re.sub(r"[^A-Za-z0-9._-]", "_", Path(filename).name)[:80] or "upload.xlsx"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        path = Path(tmp) / safe
        path.write_bytes(data)
        try:
            book = load_workbook(path, read_only=True)
            old = "Inputs" in book.sheetnames  # the import itself reads the ticker of a newer one
            header = str(book["Inputs"].cell(1, 3).value or "") if old else ticker
            book.close()
        except Exception as error:  # not an xlsx
            raise ValueError(f"not a kernel DCF workbook ({type(error).__name__})") from None
        if header.split(" ", 1)[0] != ticker:
            raise ValueError(
                f"this workbook is for {header.split(' ', 1)[0] or 'no ticker'}, not {ticker}"
            )
        day = dt.date.today().isoformat()
        row = dcf.import_sheet(store, ticker, path, on=day, reason=reason)
    store.commit()
    return row


PRIVATE_ORIGIN_ENV = "EARNINGS_SUMMARY_PRIVATE_BASE_URL"
_WEB_PORTS = {"http": 80, "https": 443}
_INLINE_TYPES = {
    "application/pdf",
    "text/plain",
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
}
_PACKED = (b"PK\x03\x04", b"\xd0\xcf\x11\xe0")  # a zip (.xlsx, .pptx, .docx), an older Office file
_DOWNLOADS = {".xlsx", ".xlsm", ".xls", ".pptx", ".ppt", ".docx", ".doc", ".zip"}


def private_origin(raw: str | None = None) -> str | None:
    """The one extra origin allowed to write: the host's private HTTPS name (a Tailscale serve
    proxy to this loopback port), set outside the repository. Only a bare ``scheme://host[:port]``
    counts; a path, query, user or another scheme is ignored, never widened."""
    value = (os.environ.get(PRIVATE_ORIGIN_ENV, "") if raw is None else raw).strip().rstrip("/")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path
        or parts.query
        or parts.fragment
    ):
        return None
    host = parts.hostname.lower()
    return f"{parts.scheme}://{host}" + (f":{port}" if port is not None else "")


def _served(host: str, origins: Collection[str]) -> bool:
    """Whether a request's ``Host`` is one this reader answers to: the host of one of
    ``origins``, with its port or none. A page elsewhere that points its own name at this
    machine (DNS rebinding) sends that name."""
    try:
        asked = urlsplit(f"//{host}")
        name, port = asked.hostname, asked.port
    except ValueError:
        return False
    if asked.netloc != host or asked.username is not None:  # more than a host and a port
        return False
    served = [urlsplit(origin) for origin in origins]
    return any(
        name == own.hostname and port in {None, own.port or _WEB_PORTS[own.scheme]}
        for own in served
    )


def _shown_as(url: str, content: bytes) -> tuple[str, str]:
    """The type and disposition stored bytes are sent with: a PDF or a picture as itself, an Office
    file or an archive as a download, and all else (HTML, SVG, XHTML, an unknown type) as plain
    text, so nothing stored ever runs."""
    if content.startswith(b"%PDF-"):  # an issuer's address often names no type
        return "application/pdf", "inline"
    name = Path(urlsplit(url).path).name
    if content.startswith(_PACKED) or Path(name).suffix.lower() in _DOWNLOADS:
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)[-80:] or "document"
        return "application/octet-stream", f'attachment; filename="{safe}"'
    guessed = mimetypes.guess_type(name)[0]
    return guessed if guessed in _INLINE_TYPES else "text/plain; charset=utf-8", "inline"


def health(db: Path) -> tuple[int, dict[str, object]]:
    """``/healthz``: whether the database opens at this code's schema (no data is read)."""
    out: dict[str, object] = {"service": "kernel-reader", "schema": SCHEMA_VERSION}
    out["gate"] = GATE_VERSION
    try:
        KernelStore.open(db).close()
    except (OSError, sqlite3.Error, SchemaVersionError) as error:
        return HTTPStatus.SERVICE_UNAVAILABLE, out | {
            "db": "unavailable",
            "reason": type(error).__name__,
        }
    return HTTPStatus.OK, out | {"db": "ok", "status": "ok"}


def make_handler(
    db: Path,
    root: Path,
    since: str,
    port: int,
    tools: Tools | None = None,
    *,
    background: bool = False,
) -> type[BaseHTTPRequestHandler]:
    """The request handler. ``background`` (on in ``serve``) puts each long LLM call behind a job
    page; without it the request waits for the answer."""
    origins = {f"http://{host}:{port}" for host in ("127.0.0.1", "localhost", "[::1]")}
    extra_origin = private_origin()
    if extra_origin:
        origins.add(extra_origin)
    kit = tools or Tools()

    class Handler(BaseHTTPRequestHandler):
        server_version = "kernel-reader"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # quiet: no request log (paths can carry journal ids only)

        def _send(
            self, status: int, body: bytes, content_type: str, extra: dict[str, str] | None = None
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; frame-ancestors 'none'",
            )
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _send_page(self, store: KernelStore, html: str, status: int = HTTPStatus.OK) -> None:
            """A rendered page, with its topbar filled in."""
            html = _with_count(store, html, root)
            self._send(status, html.encode(), "text/html; charset=utf-8")

        def _with_store(self, render: Callable[[KernelStore], str]) -> None:
            store = KernelStore.open(db)
            try:
                self._send_page(store, render(store))
            except NotFoundError as missing:
                page = _page("Not found", _empty(f"Not found: {missing}"))
                self._send_page(store, page, HTTPStatus.NOT_FOUND)
            finally:
                store.close()

        def do_GET(self) -> None:
            if not _served(self.headers.get("Host") or "", origins):
                self._send(HTTPStatus.FORBIDDEN, b"unknown host refused", "text/plain")
                return
            path = urlsplit(self.path).path.rstrip("/") or "/"
            parts = path.strip("/").split("/")
            query = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            if path == "/":
                self._with_store(lambda s: today(s, since, root))
            elif parts[0] == "c" and len(parts) == 2:
                self._with_store(lambda s: company(s, parts[1].upper(), root))
            elif parts[0] == "s" and len(parts) == 2:
                self._with_store(lambda s: source(s, parts[1]))
            elif parts[0] == "r" and len(parts) == 2 and parts[1].isdigit():
                self._with_store(lambda s: artifact_page(s, int(parts[1]), root))
            elif path == "/p":
                self._with_store(portfolio_page)
            elif path == "/risk":
                self._with_store(lambda s: risk_page(s, root, query))
            elif path == "/library":
                self._with_store(lambda s: library_page(s, root))
            elif path == "/explorer":
                self._with_store(lambda s: explorer_page(s, root, query))
            elif path == "/trust":
                self._with_store(lambda s: trust_page(s, root))
            elif parts[0] == "a" and len(parts) <= 2:
                cid = int(parts[1]) if len(parts) == 2 and parts[1].isdigit() else None
                self._with_store(lambda s: ask_or_report(s, cid, root))
            elif parts[0] == "b" and len(parts) == 2 and _SHA.fullmatch(parts[1]):
                self._bytes(parts[1])
            elif path == "/dcf/assumptions":
                self._with_store(shared_page)
            elif path == "/review":
                self._with_store(review_page)
            elif path == "/triage":
                self._with_store(lambda s: triage_page(s, query.get("t", "")))
            elif len(parts) == 3 and parts[0] == "dcf" and parts[2] == "workbook":
                self._workbook(parts[1].upper())
            elif path in _STATIC:
                content_type, content = _STATIC[path]
                self._send(HTTPStatus.OK, content, content_type, {"Cache-Control": "no-cache"})
            elif parts[0] == "jobs" and len(parts) == 2:
                self._job(parts[1])
            elif path == "/healthz":
                status, said = health(db)
                self._send(status, json.dumps(said).encode(), "application/json")
            else:
                self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")

        def _see_other(self, path: str) -> None:
            self._send(HTTPStatus.SEE_OTHER, b"", "text/plain", {"Location": path})

        def _long(self, store: KernelStore, title: str, back: str, work: Work) -> str:
            """What to show for one long LLM call: its job page, or the answer without one."""
            return start_job(db, title, back, work) if background else work(store)

        def _job(self, ident: str) -> None:
            with _JOBS_LOCK:
                job = replace(_JOBS[ident]) if ident in _JOBS else None

            def render(_: KernelStore) -> str:
                if job is None:
                    raise NotFoundError("this job (the reader forgets it after an hour)")
                return job_page(job)

            if job is not None and _reader_path(job.shown):
                self._see_other(job.shown)
            else:
                self._with_store(render)

        def _workbook(self, ticker: str) -> None:
            store = KernelStore.open(db)
            try:
                name, data = workbook(store, ticker)
            except NotFoundError as missing:
                self._send(HTTPStatus.NOT_FOUND, str(missing).encode(), "text/plain")
                return
            finally:
                store.close()
            disposition = f'attachment; filename="{name}"'
            self._send(HTTPStatus.OK, data, _XLSX, {"Content-Disposition": disposition})

        def _bytes(self, sha: str) -> None:
            store = KernelStore.open(db)
            try:
                doc = store.blob_document(sha)
                path = store.blob(sha)
            finally:
                store.close()
            if doc is None or not path.is_file():
                self._send(HTTPStatus.NOT_FOUND, b"bytes not stored", "text/plain")
                return
            content = path.read_bytes()
            shown, disposition = _shown_as(str(doc["url"] or ""), content)
            self._send(HTTPStatus.OK, content, shown, {"Content-Disposition": disposition})

        def do_POST(self) -> None:
            # A browser names the origin of every form it posts, so a write that names none is
            # refused too: another machine of the same tailnet counts as "same-site".
            if (
                self.headers.get("Origin") not in origins
                or self.headers.get("Sec-Fetch-Site") == "cross-site"
            ):
                self._send(HTTPStatus.FORBIDDEN, b"cross-origin write refused", "text/plain")
                return
            content_type = self.headers.get("Content-Type") or ""
            upload = content_type.startswith("multipart/form-data")
            length = int(self.headers.get("Content-Length") or 0)
            if length > (_UPLOAD_LIMIT if upload else _FORM_LIMIT):
                self._send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, b"too large", "text/plain")
                return
            raw = self.rfile.read(length)
            files: dict[str, tuple[str, bytes]] = {}
            try:
                if upload:
                    form, files = _multipart(content_type, raw)
                else:
                    form = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
            except (ValueError, UnicodeDecodeError):
                self._send(HTTPStatus.BAD_REQUEST, b"unreadable form", "text/plain")
                return
            back = form.get("next", "/")
            if not _reader_path(back):
                back = "/"
            waiting = back if "next" in form else "/triage"  # where an answer in Triage leads
            path = urlsplit(self.path).path.strip("/").split("/")
            store = KernelStore.open(db)
            try:
                if len(path) == 3 and path[0] == "fact" and path[1].isdigit():
                    if path[2] != "override":
                        raise ValueError(f"unknown fact action {path[2]!r}")
                    facts.override(
                        store, int(path[1]), form.get("action", ""), form.get("reason", "")
                    )
                    back = f"/s/f{path[1]}"
                elif len(path) == 3 and path[0] == "c" and path[2] == "upload":
                    doc_id = upload_document(store, path[1].upper(), form, files.get("document"))
                    back = f"/s/d{doc_id}"
                elif len(path) == 2 and path[0] == "l" and path[1] in {"add", "remove"}:
                    roster.change(
                        store,
                        form.get("list", ""),
                        form.get("ticker", ""),
                        add=path[1] == "add",
                        note=form.get("note") or None,
                    )
                elif path == ["l", "move"]:
                    move_listed(store, form)
                elif len(path) == 3 and path[0] == "alert" and path[1].isdigit():
                    store.begin()
                    store.resolve_alert(
                        int(path[1]), dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
                    )
                    store.commit()
                elif path == ["a"]:
                    ask = kit.ask
                    if ask is None:
                        raise ValueError("Ask is not available: the reader runs without a writer")
                    question = form.get("question", "").strip()
                    if not question:
                        raise ValueError("empty question")
                    given = form.get("conversation", "")
                    follow = int(given) if given.isdigit() else None
                    if follow is not None and not store.messages(follow):
                        raise ValueError(f"no conversation {follow}")
                    ticker = form.get("ticker", "").strip().upper()
                    if follow is None and not ticker:
                        raise ValueError("name a ticker or PORTFOLIO")

                    def answer(own: KernelStore) -> str:
                        cid = ask(own, ticker, question, follow)
                        return f"/a/{cid}" if cid is not None else "/a"

                    asked_from = f"/a/{follow}" if follow is not None else "/a"
                    back = self._long(store, "Ask", asked_from, answer)
                elif path == ["review"]:
                    review.answer(store, form.get("key", ""), form.get("answer", ""))
                    back = "/review"
                elif len(path) == 3 and path[0] == "decision" and path[1].isdigit():
                    back = waiting
                    _explain_or_archive(store, int(path[1]), path[2], form)
                elif len(path) == 3 and path[0] == "redteam" and path[1].isdigit():
                    from kernel import lenses  # it loads the lens writers; only an answer needs it

                    back = waiting
                    if path[2] != "respond":
                        raise ValueError(f"unknown red-team action {path[2]!r}")
                    lenses.respond(store, int(path[1]), form.get("action", ""), form.get("note"))
                elif path == ["alerts", "dismiss"]:
                    back = waiting
                    _dismiss_matching(store, form)
                elif path == ["dcf", "assumptions"]:
                    lines = shared_post(store, form)
                    if lines is not None:
                        page = shared_page(store, lines)
                        self._send_page(store, page)
                        return
                    back = "/dcf/assumptions"
                elif len(path) == 3 and path[0] == "dcf":
                    shown = self._dcf_tool(store, path[1].upper(), path[2], form, files)
                    if shown is not None and not _reader_path(shown):
                        self._send_page(store, shown)
                        return
                    back = shown or f"/c/{quote(path[1].upper())}"
                elif len(path) == 2 and path[0] == "dcf":
                    changes = {k[3:]: v for k, v in form.items() if k.startswith("in:")}
                    base = dcf.latest(store, path[1].upper())
                    today = dt.date.today().isoformat()
                    loaded: object = json.loads(base["detail_json"] or "{}") if base else {}
                    stored = (
                        cast(dict[str, object], loaded).get("inputs")
                        if isinstance(loaded, dict)
                        else None
                    )
                    known = (
                        cast(dict[str, object], stored)
                        if isinstance(stored, dict)
                        else dict(dcf.seed(store, path[1].upper(), on=today)[0])
                    )
                    changes = {k: v for k, v in changes.items() if str(known.get(k)) != v}
                    preview = form.get("action") != "save"
                    who, why = path[1].upper(), form.get("reason")
                    done = (
                        dcf.edit(store, who, changes, on=today, preview=preview, reason=why)
                        if base
                        else dcf.new(store, who, changes, on=today, preview=preview)
                    )
                    if preview and isinstance(done, dict):
                        page = _page(
                            "DCF preview",
                            _mast(f"{path[1].upper()} DCF", "Preview")
                            + dcf_panel(store, path[1].upper(), done),
                        )
                        self._send_page(store, page)
                        return
                    store.commit()
                    back = f"/c/{quote(path[1].upper())}"
                else:
                    self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")
                    return
            except ValueError as refused:
                if store.in_transaction:
                    store.rollback()
                page = _page(
                    "Refused",
                    _mast("Not done", "Refused")
                    + f"<p>{escape(str(refused))}</p><p>{_anchor(back, 'Back')}</p>",
                )
                self._send_page(store, page, HTTPStatus.BAD_REQUEST)
                return
            finally:
                store.close()
            self._see_other(back)

        def _dcf_tool(
            self,
            store: KernelStore,
            ticker: str,
            verb: str,
            form: dict[str, str],
            files: dict[str, tuple[str, bytes]],
        ) -> str | None:
            """One workbook action; a page to show (rebuild preview, the assumption pass), the
            path of a job's page, or None to go back to the company page."""
            day = dt.date.today().isoformat()
            why = form.get("reason", "").strip() or None
            if verb == "import":
                if "workbook" not in files or not files["workbook"][1]:
                    raise ValueError("choose the edited workbook first")
                import_workbook(store, ticker, *files["workbook"], why)
            elif verb == "push":
                if kit.push is None:
                    raise ValueError("Google Sheets is not wired in this reader")
                try:
                    kit.push(
                        store,
                        ticker,
                        form.get("share_with", "").strip() or None,
                        form.get("overwrite") == "1",
                    )
                except dcf_sheets.SheetEditedError as edited:
                    return sheet_edited_page(ticker, str(edited))
                except dcf_sheets.SheetGoneError as gone:
                    return sheet_gone_page(ticker, str(gone))
            elif verb == "pull":
                if kit.pull is None:
                    raise ValueError("Google Sheets is not wired in this reader")
                kit.pull(store, ticker, why)
                store.commit()
            elif verb == "rebuild":
                saving = form.get("action") == "save"
                done = dcf.rebuild(store, ticker, on=day, preview=not saving)
                if isinstance(done, dict):
                    return rebuild_page(ticker, done)
                store.commit()
            elif verb == "signoff":
                run = dcf.latest(store, ticker)
                if run is not None and form.get("run", str(run["id"])) != str(run["id"]):
                    raise ValueError("a newer run is stored: review it before you sign it off")
                dcf.signoff(store, ticker, why or "No reason given", on=day, save_run=True)
            elif verb == "assume" and form.get("action") == "save":
                loaded: object = json.loads(form.get("proposal") or "{}")
                if not isinstance(loaded, dict):
                    raise ValueError("the reviewed proposal is missing")
                dcf_assume.save(store, ticker, cast(dict[str, Any], loaded), on=day)
                store.commit()
            elif verb == "assume":
                assume = kit.assume
                if assume is None:
                    raise ValueError("the assumption pass needs the LLM writer (kernel serve)")
                title, back = f"{ticker} DCF assumptions", f"/c/{quote(ticker)}"
                return self._long(
                    store, title, back, lambda own: assume_page(own, ticker, assume(own, ticker))
                )
            else:
                raise ValueError(f"unknown DCF action {verb!r}")
            return None

    return Handler


def serve(
    db: Path, *, root: Path, since: str, port: int = PORT, tools: Tools | None = None
) -> None:
    """Serve on loopback only until interrupted."""
    KernelStore.open(db).close()  # refuse early on a wrong schema version
    handler = make_handler(db, root, since, port, tools, background=True)
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    print(f"kernel reader on http://127.0.0.1:{port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
