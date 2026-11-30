"""``kernel serve``: the owner's read-only reader over a kernel database (loopback only).

Today lists each portfolio issuer with its case and what changed; Company shows the readout
with every cite linked, the code verdicts and the journal; ``/s/<f|p|d><id>`` is the one
source panel; ``/b/<sha>`` serves stored bytes. Writes are owner actions only (POST, same
origin, loopback): journal, lists, decision drafts, red-team responses, tenets, the DCF
editor and its workbook (download, upload, Google Sheets push and pull, rebuild, assumption
pass), and Ask with follow-up turns. Calls outside the database come in as ``Tools``.
"""

from __future__ import annotations

import datetime as dt
import json
import mimetypes
import os
import re
import sqlite3
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from email.parser import BytesParser
from email.policy import HTTP
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, quote, urlsplit

from kernel import (
    acquire,
    commitments,
    dcf,
    dcf_assume,
    dcf_sheets,
    drafts,
    etf,
    extract,
    factors,
    facts,
    guards,
    insiders,
    journal,
    lenses,
    lifecycle,
    loop,
    portfolio,
    prebrief,
    review,
    risk,
    roster,
    segments,
    sweep,
    tenets,
    thesis,
    valuation,
)
from kernel.artifacts import GATE_VERSION
from kernel.store import SCHEMA_VERSION, KernelStore, SchemaVersionError
from ui.controls import controls_css, controls_js
from ui.tokens import palette_css

PORT = 7431
_CITE = re.compile(r"\[(f|p|t|s|d):([A-Za-z0-9_.@-]+)\]")
_SHA = re.compile(r"[0-9a-f]{64}")
_TONE = {
    "met": "ok",
    "intact": "ok",
    "watch": "warn",
    "pressured": "warn",
    "broken": "bad",
    "cannot_judge": "",
    "beat": "ok",
    "missed": "bad",
    "refused": "bad",
    "naked_position": "bad",
}
_LOCAL_CSS = """
body { margin: 0; background: var(--bg); color: var(--fg); font-family: var(--sans); }
header.top { display: flex; gap: var(--sp-4); align-items: baseline; flex-wrap: wrap;
  padding: var(--sp-3) var(--sp-4); border-bottom: 1px solid var(--border); }
header.top a { color: var(--fg-soft); text-decoration: none; font-weight: 600; }
header.top a:hover { color: var(--accent); }
main { padding: var(--sp-4); }
.k-doc { margin: 0 auto; }
.prose { font-family: var(--serif); line-height: 1.6; }
.prose h2 { font-family: var(--sans); font-size: var(--fs-title); margin: var(--sp-5) 0 var(--sp-2); }
.nowrap { white-space: nowrap; }
.wrap { overflow-wrap: anywhere; }
.mono, td.num { font-family: var(--mono); font-variant-numeric: tabular-nums; }
td.num { white-space: nowrap; }
a.k-fn { text-decoration: none; }
a.k-fn + a.k-fn { margin-left: 3px; }
table.t { width: 100%; border-collapse: collapse; font-size: var(--fs-body); }
table.t th, table.t td { text-align: left; padding: 6px 10px; border-bottom: 1px solid var(--hairline);
  vertical-align: top; }
table.t th { font-size: var(--fs-caption); color: var(--muted); font-weight: 600; }
table.t td.cited { outline: 2px solid var(--accent); outline-offset: -2px; }
table.t tr:target { background: color-mix(in srgb, var(--accent) 10%, transparent); }
section { margin-top: var(--sp-5); }
form.inline { display: inline-flex; gap: 4px; margin: 0; }
form.add { display: grid; gap: var(--sp-2); grid-template-columns: 8rem 6rem 1fr auto; }
form.add textarea { min-height: 2.4rem; font: inherit; }
input, select, textarea { font: inherit; background: var(--surface); color: var(--fg);
  border: 1px solid var(--border); border-radius: var(--radius-sm); padding: 3px 6px; }
.scroll { overflow-x: auto; }
dl.kv { display: grid; grid-template-columns: max-content 1fr; gap: 4px var(--sp-3); margin: 0; }
dl.kv dt { color: var(--muted); font-size: var(--fs-caption); }
dl.kv dd { margin: 0; min-width: 0; overflow-wrap: anywhere; }
pre.passage { white-space: pre-wrap; font-family: var(--serif); background: var(--paper);
  padding: var(--sp-3); border-radius: var(--radius); max-height: 32rem; overflow: auto; }
.rv-bar { position: sticky; top: 0; z-index: 5; background: var(--bg); padding: var(--sp-2) 0;
  border-bottom: 1px solid var(--border); }
.rv-row { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; gap: var(--sp-1) var(--sp-3);
  align-items: start; padding: var(--sp-2) 0; border-bottom: 1px solid var(--hairline); }
.rv-row input[type=checkbox] { margin-top: 3px; }
.rv-pick { display: flex; gap: var(--sp-1); }
.rv-what p { margin: 2px 0 0; color: var(--fg-soft); overflow-wrap: anywhere; }
.rv-head { display: flex; gap: var(--sp-2); align-items: baseline; flex-wrap: wrap; }
.rv-only .rv-row:not([data-mark='']) { display: none; }
.rt-act, .dcf-tools { display: flex; flex-wrap: wrap; gap: var(--sp-1) var(--sp-2); align-items: center;
  margin-top: var(--sp-2); }
.rt-act input, .dcf-tools input { min-width: 0; max-width: 100%; }
form.inline { flex-wrap: wrap; max-width: 100%; }
form.draft-fix > * { min-width: 0; width: 100%; box-sizing: border-box; }
form.add.tenet { grid-template-columns: 1fr 14rem auto; }
form.add.ask-more { grid-template-columns: 1fr auto; }
form.draft-fix { display: grid; gap: var(--sp-1); grid-template-columns: repeat(4, minmax(0, 1fr));
  margin-top: var(--sp-1); }
form.draft-fix textarea, form.draft-fix button { grid-column: 1 / -1; font: inherit; }
.arm { display: inline-flex; gap: var(--sp-1); align-items: center; flex-wrap: wrap; }
.arm[hidden] { display: none; }
form.add.anchor-add, form.add.fact-decide { grid-template-columns: 1fr; max-width: 48rem; }
form.add[hidden] { display: none; }
form.add .intent-fields { display: none; grid-column: 1 / -1; gap: var(--sp-3); flex-wrap: wrap; align-items: center; }
form.add:has(option[value='intent']:checked) .intent-fields { display: flex; }
form.add .intent-fields input { width: 6rem; }
tr.why td { padding-top: 0; padding-left: var(--sp-4); white-space: normal; }
.anchor-note { font-family: var(--sans); font-size: var(--fs-body); margin: var(--sp-1) 0 var(--sp-2);
  padding: var(--sp-1) var(--sp-2); border-left: 3px solid var(--accent); background: var(--paper);
  overflow-wrap: anywhere; }
li.anchor-li { list-style: none; }
form.upload input[type=file] { max-width: 100%; }
@media (max-width: 720px) {
  .rv-row { grid-template-columns: auto minmax(0, 1fr); }
  .rv-pick { grid-column: 2; }
}
@media (max-width: 720px) {
  main { padding: var(--sp-3); }
  form.add { grid-template-columns: 1fr 1fr; }
  form.add textarea, form.add button { grid-column: 1 / -1; }
  form.add:has(.intent-fields) > button { order: 1; }
  form.add.tenet, form.add.ask-more { grid-template-columns: 1fr; }
  form.draft-fix { grid-template-columns: 1fr 1fr; }
  .hide-narrow { display: none; }
}
"""
_THEME = (
    "<script>if(matchMedia('(prefers-color-scheme: dark)').matches)"
    "document.documentElement.dataset.theme='dark'</script>"
)


class NotFoundError(Exception):
    pass


# --- small HTML helpers ----------------------------------------------------------------------


def _page(title: str, body: str) -> str:
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{escape(title)} · kernel</title>{_THEME}<style>{palette_css()}{controls_css()}"
        f"{_LOCAL_CSS}</style></head><body><header class='top'>"
        "<a href='/'>Today</a><a href='/p'>Portfolio</a><a href='/risk'>Risk</a><a href='/j'>Journal</a>"
        "<a href='/a'>Ask history</a><a href='/review'>Review</a></header>"
        f"<main><div class='k-doc'>{body}</div></main>"
        f"<script data-k-select-runtime>{controls_js()}</script></body></html>"
    )


def _pill(status: str | None) -> str:
    label = (status or "none").replace("_", " ")
    tone = _TONE.get(status or "", "")
    return f"<span class='k-pill{' k-pill-' + tone if tone else ''}'>{escape(label)}</span>"


def _mast(title: str, meta: str = "") -> str:
    return (
        f"<div class='k-doc-mast'><span class='k-label k-label-mark'>{escape(meta)}</span>"
        f"<h1 class='k-section-title'>{escape(title)}</h1></div>"
    )


def _section(title: str, inner: str) -> str:
    return f"<section><h2 class='k-section-title'>{escape(title)}</h2>{inner}</section>"


def _empty(line: str) -> str:
    return f"<p class='k-empty'>{escape(line)}</p>"


def _table(headers: Sequence[str], rows: Sequence[str]) -> str:
    head = "".join(f"<th>{escape(h)}</th>" for h in headers)
    return (
        f"<div class='k-table-shell scroll'><table class='t'><thead><tr>{head}</tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></div>"
    )


def _cites(text: str) -> str:
    """Escape ``text`` and turn each cite token into a link to its source."""

    def link(match: re.Match[str]) -> str:
        kind, ref = match.group(1), match.group(2)
        href = f"#t-{ref}" if kind == "t" else f"/s/{kind}{ref}"
        return f"<a class='k-fn' href='{escape(href)}'>{kind}{escape(ref)}</a>"

    out: list[str] = []
    last = 0
    for match in _CITE.finditer(text):
        out.append(_bold(text[last : match.start()]))
        out.append(link(match))
        last = match.end()
    out.append(_bold(text[last:]))
    return "".join(out)


def _bold(text: str) -> str:
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escape(text))


def markdown(body: str, notes: Mapping[int, str] | None = None) -> str:
    """The readout's Markdown subset: ``##`` headings, ``-`` bullets, paragraphs, bold.
    ``notes`` puts HTML (anchored comments) after the element of that source line."""
    html: list[str] = []
    in_list = False
    for index, line in enumerate(body.splitlines()):
        stripped = line.strip()
        if stripped.startswith("- ") and not in_list:
            html.append("<ul>")
            in_list = True
        elif not stripped.startswith("- ") and in_list:
            html.append("</ul>")
            in_list = False
        if not stripped:
            continue
        note = (notes or {}).get(index, "")
        if stripped.startswith("#"):
            level = min(len(stripped) - len(stripped.lstrip("#")) + 1, 4)
            html.append(f"<h{level}>{_cites(stripped.lstrip('# '))}</h{level}>")
        elif stripped.startswith("- "):
            html.append(f"<li>{_cites(stripped[2:])}</li>")
            note = note and f"<li class='anchor-li'>{note}</li>"
        else:
            html.append(f"<p>{_cites(stripped)}</p>")
        html.append(note)
    if in_list:
        html.append("</ul>")
    return "".join(html)


def plain_lines(body: str) -> list[tuple[str, bool]]:
    """Each source line as the page shows its text (cites as ``f12``, no ``**``), and
    whether it is a heading: what ``journal.attach`` matches a quote against."""
    out: list[tuple[str, bool]] = []
    for line in body.splitlines():
        stripped = line.strip()
        heading = stripped.startswith("#")
        text = stripped.lstrip("# ") if heading else stripped.removeprefix("- ")
        text = _CITE.sub(lambda m: m.group(1) + m.group(2), text)
        out.append((re.sub(r"\*\*(.+?)\*\*", r"\1", text), heading))
    return out


def _note(row: sqlite3.Row, how: str) -> str:
    placed = {"quote": "", "section": " · re-attached to its section"}.get(how, "")
    return (
        f"<aside class='anchor-note' id='c{row['id']}'><span class='k-label'>"
        f"{escape(str(row['kind']))} · {escape(str(row['created_at'])[:10])}{placed} · "
        f"<a href='/j#j{row['id']}'>journal</a></span> {escape(str(row['body']))}</aside>"
    )


def anchored_prose(store: KernelStore, artifact: sqlite3.Row) -> str:
    """A readout or memo with the owner's comments beside their anchors, and a form that
    takes a comment on selected text. A comment made on an earlier render re-attaches by
    its quote and context, else to its section; a kernel comment that finds neither is
    listed below. A carried legacy comment shows only where its quote or section is found."""
    body = str(artifact["body_md"])
    issuer = artifact["issuer_id"]
    lines = plain_lines(body)
    notes: dict[int, str] = {}
    lost: list[str] = []
    for row, at in journal.anchored(store, int(issuer)) if issuer is not None else []:
        if at.get("artifact_kind") not in (None, artifact["kind"]):
            continue
        line, how = journal.attach(lines, at)
        if line is not None:
            notes[line] = notes.get(line, "") + _note(row, how)
        elif at.get("artifact_kind"):
            quoted = f"<q>{escape(str(at.get('quote') or at.get('section') or ''))}</q> "
            lost.append(f"<li>{quoted}{_note(row, how)}</li>")
    form = (
        f"<form class='add anchor-add' method='post' action='/comment' hidden>"
        f"<input type='hidden' name='artifact_id' value='{artifact['id']}'>"
        "<input type='hidden' name='quote'><input type='hidden' name='before'>"
        "<input type='hidden' name='after'><input type='hidden' name='section'>"
        "<input type='hidden' name='next'>"
        "<p class='k-label'>Comment on <q class='anchor-quote'></q></p>"
        "<textarea name='body' rows='2' required aria-label='Comment'></textarea>"
        "<div><button class='k-btn k-btn-primary k-btn-sm'>Save comment</button> "
        "<button type='button' class='k-btn k-btn-quiet k-btn-sm' "
        "onclick='this.form.hidden = true'>Cancel</button></div></form>"
    )
    missing = (
        _section("Comments whose passage changed", f"<ul>{''.join(lost)}</ul>") if lost else ""
    )
    return (
        f"<div class='prose' data-anchor-artifact='{artifact['id']}'>{markdown(body, notes)}</div>"
        f"<p class='k-label'>Select text above to comment on it.</p>{form}{missing}"
        f"<script>{_ANCHOR_JS}</script>"
    )


def _number(value: float | None, unit: str | None) -> str:
    if value is None:
        return "—"
    if unit == "percent":
        return f"{value:,.2f}%"
    if abs(value) >= 1e9:
        return f"{value / 1e9:,.2f}B"
    if abs(value) >= 1e6:
        return f"{value / 1e6:,.1f}M"
    return f"{value:,.4g}"


# --- pages -----------------------------------------------------------------------------------


def _latest_readout(store: KernelStore, issuer_id: int) -> sqlite3.Row | None:
    found = store.artifacts_for(issuer_id, loop.KIND)
    if not found:
        return None
    return store.artifact(
        kind=loop.KIND, issuer_id=issuer_id, period_end=str(found[-1]["period_end"])
    )


def _changes(store: KernelStore, issuer_id: int) -> tuple[str | None, list[str]]:
    """The latest quarter's case and the rules whose verdict moved since the prior quarter."""
    periods = store.thesis_periods(issuer_id)
    if not periods:
        return None, []
    latest = {
        str(r["line_key"]): str(r["status"]) for r in store.thesis_checks(issuer_id, periods[0])
    }
    prior = (
        {str(r["line_key"]): str(r["status"]) for r in store.thesis_checks(issuer_id, periods[1])}
        if len(periods) > 1
        else {}
    )
    moved = [
        f"{key}: {prior[key]} → {status}"
        for key, status in sorted(latest.items())
        if key in prior and prior[key] != status and not key.startswith(thesis.CASE)
    ]
    return latest.get(thesis.CASE), moved


def _alerts(rows: Sequence[sqlite3.Row], back: str) -> str:
    """Open disclosure changes (``sweep.run``) by name and quarter, newest first: the five
    that matter most shown, the rest behind a fold, each kind defined on hover and below."""
    groups = sweep.grouped(rows)
    if not groups:
        return _empty("No open disclosure change.")

    def line(r: sqlite3.Row) -> str:
        kind = str(r["kind"])
        return (
            f"<tr><td><span title='{escape(sweep.definition(kind))}'>"
            f"{escape(sweep.label(kind))}</span></td>"
            f"<td class='wrap'>{_cites(sweep.plain(str(r['body'])))}</td><td>"
            f"<form method='post' action='/alert/{r['id']}/dismiss'>"
            f"<input type='hidden' name='next' value='{escape(back)}'>"
            "<button class='k-btn k-btn-quiet k-btn-sm'>dismiss</button></form></td></tr>"
        )

    out: list[str] = []
    kinds: set[str] = set()
    head = ["Change", "What", ""]
    for ticker, end, ranked in groups:
        kinds |= {str(r["kind"]) for r in ranked}
        top, rest = ranked[: sweep.VIEW_CAP], ranked[sweep.VIEW_CAP :]
        out.append(
            f"<h3 class='k-label'><a class='mono' href='/c/{quote(ticker)}'>{escape(ticker)}</a>"
            f" · quarter ending {escape(end)}</h3>" + _table(head, [line(r) for r in top])
        )
        if rest:
            out.append(
                f"<details><summary class='k-label'>{len(rest)} more</summary>"
                + _table(head, [line(r) for r in rest])
                + "</details>"
            )
    meanings = "".join(
        f"<dt>{escape(sweep.label(k))}</dt><dd>{escape(sweep.definition(k))}</dd>"
        for k in sorted(kinds)
        if sweep.definition(k)
    )
    return "".join(out) + (
        "<details><summary class='k-label'>What these measure</summary>"
        f"<dl class='kv'>{meanings}</dl></details>"
        if meanings
        else ""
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


def today(store: KernelStore, since: str, root: Path) -> str:
    rows: list[str] = []
    for ticker in store.portfolio_tickers():
        issuer_id = store.issuer_id(ticker)
        assert issuer_id is not None
        readout = _latest_readout(store, issuer_id)
        case, moved = _changes(store, issuer_id)
        period = str(readout["period_end"])[:10] if readout else "—"
        rows.append(
            f"<tr><td><a class='mono' href='/c/{quote(ticker)}'>{escape(ticker)}</a></td>"
            f"<td class='num'>{escape(period)}</td><td>{_pill(case)}</td>"
            f"<td>{escape('; '.join(moved)) or '<span class=k-empty>no change</span>'}</td></tr>"
        )
    due = [r for r in loop.coverage(store, since=since, root=root) if r.get("status") == "due"]
    due_html = (
        _table(
            ["Ticker", "Quarter", "Sources", "Arrived"],
            [
                f"<tr><td class='mono'>{escape(r['ticker'])}</td><td class='num'>{escape(str(r['period_end']))}</td>"
                f"<td>{escape(', '.join(r.get('sources', [])))}</td>"
                f"<td class='num'>{escape(str(r.get('arrived_at') or '—'))}</td></tr>"
                for r in due
            ],
        )
        if due
        else _empty("No readout is due.")
    )
    open_items = store.journal(status="open")
    dropped = loop.uncovered(store, root)
    dropped_html = (
        "<p>The loop no longer reads these names (sold, or missing from the tracker): "
        + ", ".join(f"<a class='mono' href='/c/{quote(t)}'>{escape(t)}</a>" for t in dropped)
        + ".</p>"
        if dropped
        else ""
    )
    return _page(
        "Today",
        _mast("Today", dt.date.today().isoformat())
        + _section(
            "Portfolio", _table(["Ticker", "Quarter", "Case", "Changed since prior quarter"], rows)
        )
        + dropped_html
        + _section(f"Decision drafts ({len(_draft_groups(store)[0])})", _drafts(store))
        + _section("Coming prints", _coming(store, root))
        + _section("Readouts due", due_html)
        + _section("Disclosure changes", _alerts(store.alerts(limit=10_000), "/"))
        + _section("Evaluation list", _owner_list(store, "evaluation", root))
        + _section("Watchlist", _owner_list(store, "watchlist", root))
        + _section(f"Open journal ({len(open_items)})", _journal_list(open_items[:20], "/"))
        + _section("Add to the journal", _journal_form(None, "/")),
    )


def _claim_row(claim: commitments.Claim, outcome: commitments.Outcome | None) -> str:
    said = f"{claim.comparator} {_number(claim.low, claim.unit)}" + (
        f" to {_number(claim.high, claim.unit)}" if claim.high is not None else ""
    )
    status = outcome.status if outcome else "open"
    reported = (
        f" <a href='/s/f{outcome.reported_fact_id}'>{_number(outcome.reported, claim.unit)}</a>"
        if outcome and outcome.reported_fact_id is not None
        else ""
    )
    return (
        f"<tr><td class='num'>{escape(claim.made)}</td><td class='num'>{escape(claim.target)}</td>"
        f"<td>{escape(claim.metric_key)}</td>"
        f"<td><a href='/s/f{claim.fact_id}' title='{escape(claim.quote)}'>{escape(said)}</a></td>"
        f"<td>{_pill(status)}{reported}</td></tr>"
    )


def _coming(store: KernelStore, root: Path) -> str:
    """Each covered name's expected print (an estimate) and its pre-earnings brief."""
    rows: list[tuple[str, str]] = []
    refused: dict[tuple[str, str], list[dict[str, str]]] = {}
    for run in store.runs(prebrief.KIND):  # the latest refusal per print wins
        detail = json.loads(run["detail_json"] or "{}")
        if run["status"] == "refused":
            refused[(detail.get("ticker"), detail.get("period_end"))] = detail.get("failures", [])
    for ticker in loop.covered(store, root):
        plan = prebrief.schedule(store, ticker)
        issuer_id = store.issuer_id(ticker)
        if plan is None or issuer_id is None or prebrief.printed(store, plan):
            continue
        brief = store.artifact(kind=prebrief.KIND, issuer_id=issuer_id, period_end=plan.period_end)
        failed = refused.get((ticker, plan.period_end))
        if brief is not None:
            link = f"<a href='/r/{brief['id']}'>brief</a>"
        elif failed is not None:
            items = "".join(
                f"<li>{escape(f.get('reason', ''))} {escape(f.get('figure', ''))}</li>"
                for f in failed
            )
            link = (
                f"<details><summary>{_pill('refused')} {len(failed)} gate failures"
                f"</summary><ul>{items}</ul></details>"
            )
        else:
            link = f"<span class='k-empty'>due {escape(plan.due)}</span>"
        rows.append(
            (
                plan.expected_print,
                f"<tr><td><a class='mono' href='/c/{quote(ticker)}'>{escape(ticker)}</a></td>"
                f"<td class='num'>{escape(plan.period_end)}</td>"
                f"<td class='num'>{escape(plan.expected_print)}</td><td>{link}</td></tr>",
            )
        )
    if not rows:
        return _empty("No coming print is dated yet.")
    return _table(["Ticker", "Quarter", "Expected print", "Brief"], [r for _, r in sorted(rows)])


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
        label = escape(rule.narrative if rule and rule.narrative else key)
        soft = " <span class='k-chip'>soft</span>" if rule and rule.soft else ""
        rows.append(
            f"<tr id='t-{escape(key)}'><td><span class='mono'>{escape(key)}</span>{soft}"
            f"<br><small>{label}</small></td><td>{_pill(str(check['status']))}"
            f"<br><small>{escape(str(check['reason'] or '').replace('_', ' '))}</small></td>"
            f"<td class='num nowrap'>{quarters}</td></tr>"
        )
    return rows


def _guard_check(store: KernelStore, ticker: str, owner: thesis.Thesis | None) -> str:
    """Rules that cannot do their job on the last 8 quarters, from the loop's newest daily
    guard audit (``guards.record``); the page never re-judges the quarters itself."""
    run = store.last_detail(guards.JOB)
    detail = cast(dict[str, Any], json.loads(run["detail_json"] or "{}")) if run else {}
    bare = cast(dict[str, str], detail.get("naked") or {}).get(ticker.upper())
    naked = (
        f"<p>{_pill('naked_position')} <small>held, but {escape(bare)}</small></p>" if bare else ""
    )
    if owner is None:
        return _section("Guard check", naked) if naked else ""
    if ticker.upper() not in detail.get("tickers", []):
        return _section(
            "Guard check", _empty("Not audited yet: the loop audits the guards once a day.")
        )
    when = f"Audited {str(run['started_at'])[:10]}" if run else ""
    rows = [cast(dict[str, Any], a) for a in detail.get("flagged", [])]
    flagged = [a for a in rows if a.get("ticker") == ticker.upper()]
    if not flagged:
        return _section(
            "Guard check", naked + _empty(f"{when}: every rule can fire on the last 8 quarters.")
        )
    items: list[str] = []
    for item in flagged:
        hits = [cast(dict[str, str], hit) for hit in item.get("hits", [])][:2]
        found = "".join(
            f"<li><small>{escape(hit['where'])}: <a href='/s/{escape(hit['ref'])}'>"
            f"{escape(hit['ref'])}</a> “{escape(hit['text'][:140])}”</small></li>"
            if hit["ref"].startswith("p")
            else f"<li><small>Stored as <span class='mono wrap'>{escape(hit['ref'])}</span>"
            f" ({escape(hit['where'])})</small></li>"
            for hit in hits
        )
        if found:  # the evidence stays folded behind the finding
            found = (
                f"<details><summary class='k-label'>Where the wording is ({len(hits)})</summary>"
                f"<ul>{found}</ul></details>"
            )
        valued = sum(value is not None for value in item.get("values", []))
        items.append(
            f"<li><span class='mono wrap'>{escape(str(item['rule_id']))}</span> "
            f"{_pill(str(item['verdict']))} <small>{valued} of "
            f"{len(item.get('quarters', []))} quarters with a value</small>"
            f"<br><small class='wrap'>{escape(str(item['why']))}</small>{found}</li>"
        )
    return _section(
        f"Guard check ({len(flagged)})",
        f"<p class='k-label'>{escape(when)}</p>{naked}<ul>{''.join(items)}</ul>",
    )


def company(store: KernelStore, ticker: str, root: Path) -> str:
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        raise NotFoundError(ticker)
    readout = _latest_readout(store, issuer_id)
    owner = thesis.get(ticker, root)
    periods = store.thesis_periods(issuer_id)
    checks = store.thesis_checks(issuer_id, periods[0]) if periods else []
    body = _mast(ticker.upper(), "Company")
    if readout:
        body += (
            f"<p class='k-label'>Readout · {escape(str(readout['period_end'])[:10])} · "
            f"{escape(str(readout['verification']))} · {escape(str(readout['model'] or ''))}</p>"
            + anchored_prose(store, readout)
        )
    else:
        body += _empty("No readout yet.")
    body += _section(
        f"Thesis rules · {periods[0] if periods else 'no check'}",
        _table(["Rule", "Verdict", "Quarters"], _rule_rows(checks, owner))
        if checks
        else _empty("No code verdicts yet."),
    )
    body += _guard_check(store, ticker, owner)
    said = commitments.claims(store, ticker)
    if said:
        outcomes = {
            o.claim.fact_id: o
            for target in {c.target for c in said}
            for o in commitments.judge(store, ticker, target)
        }
        body += _section(
            f"Management commitments ({len(said)})",
            _table(
                ["Made", "About", "Metric", "Said", "Outcome"],
                [_claim_row(c, outcomes.get(c.fact_id)) for c in reversed(said)],
            ),
        )
    others = [a for a in store.artifact_list(issuer_id) if not readout or a["id"] != readout["id"]]
    if others:
        body += _section(
            "Other artifacts",
            "<ul>"
            + "".join(
                f"<li><a href='/r/{a['id']}'>{escape(str(a['kind']))} {escape(str(a['period_end'])[:10])}</a> "
                f"<span class='k-label'>{escape(str(a['created_at'])[:16])}</span></li>"
                for a in others
            )
            + "</ul>",
        )
    here = f"/c/{quote(ticker)}"
    body += _section("Insider trades", _insiders(store, ticker))
    body += _section("Business factors", _factors(store, ticker))
    body += _section("Segment history", _segment_history(store, ticker))
    body += _section(
        "Disclosure changes", _alerts(store.alerts(issuer_id=issuer_id, limit=10_000), here)
    )
    body += _fact_decisions(store, issuer_id)
    body += _section("Add an issuer document", _upload_form(ticker))
    body += _section("Valuation", _stored_valuation(store, issuer_id))
    body += _section("DCF", dcf_panel(store, ticker))
    body += _section(
        "Journal",
        _tracker_gap(store, ticker) + _journal_list(store.journal(issuer_id=issuer_id), here),
    )
    body += _section("Ask", _ask_form(ticker))
    body += _section("Add to the journal", _journal_form(ticker, here))
    return _page(ticker.upper(), body)


def artifact_page(store: KernelStore, artifact_id: int) -> str:
    row = store.artifact_by_id(artifact_id)
    if row is None:
        raise NotFoundError(str(artifact_id))
    title = f"{row['ticker'] or ''} {row['kind']} {str(row['period_end'])[:10]}"
    return _page(title, _mast(title, str(row["verification"])) + anchored_prose(store, row))


def _document_block(doc: sqlite3.Row, page: int | None = None) -> str:
    sha = doc["sha256"]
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
        f"<dt>Filed</dt><dd class='mono'>{escape(str(doc['filed_at'] or doc['fetched_at'] or '—'))}</dd>"
        f"<dt>Accession</dt><dd class='mono'>{escape(str(doc['accession'] or '—'))}</dd>"
        f"<dt>Source</dt><dd>{_source_link(str(doc['url'] or ''))}</dd></dl><p>{link}</p>"
    )


def _source_link(url: str) -> str:
    """A web source links out; a local file's locator (``file:<name>#sha256=``) is text."""
    if url.startswith(("https://", "http://")):
        return f"<a href='{escape(url)}' rel='noreferrer'>{escape(url)}</a>"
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
        page = json.loads(passage["locator_json"] or "{}").get("page")
        return _page(
            token,
            _mast(f"Passage p{ident}", "Source")
            + _passage_block(passage)
            + _section("Document", _document_block(doc, page)),
        )
    rows = store.facts_by_id([ident])
    if not rows:
        raise NotFoundError(token)
    fact = rows[0]
    ticker = store.ticker(int(fact["issuer_id"]))
    resolved = facts.get(
        store, ticker, [str(fact["metric_key"])], periods=[str(fact["period_end"])]
    )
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
    body = _mast(f"{ticker} {fact['metric_key']}", f"Fact f{ident} · {fact['kind']}") + (
        "<dl class='kv'>"
        f"<dt>Value</dt><dd class='mono'>{value} {escape(str(fact['currency'] or fact['unit'] or ''))}</dd>"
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
    body += _section("Owner decision", _fact_decision(store, fact))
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
            body += _section("Document", _document_block(doc[0], locator.get("page")))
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


_DECISION_FIELDS = (
    ("recommendation_kind", ""),
    ("recommendation_value", ""),
    ("conviction", "conviction "),
    ("user_action_kind", ""),
    ("outcome_label", "outcome "),
    ("outcome_pct", "outcome % "),
    ("falsifier", "falsifier: "),
)


_INTENT_FIELDS = (("intent_kind", ""), ("intent_value", ""))


def _decision(row: sqlite3.Row) -> str:
    """A decision's or sizing intent's structured fields; legacy kept the call there, not in
    the note. A decision checkpoint names how many records it made."""
    fields = {"decision": _DECISION_FIELDS, "intent": _INTENT_FIELDS}.get(str(row["kind"]))
    if fields is None or not row["detail_json"]:
        return ""
    detail = json.loads(str(row["detail_json"]))
    parts = [
        f"{label}{f'{v:.3g}' if isinstance(v := detail[k], float) else v}"
        for k, label in fields
        if detail.get(k) not in (None, "")
    ]
    made = cast(dict[str, list[object]], detail.get("journal_ids") or {})
    if "checkpoint" in detail:
        parts.append(
            "checkpoint: "
            + ", ".join(f"{len(v)} {k.replace('_', ' ')}" for k, v in sorted(made.items()))
        )
    return f"<br><small>{escape(' · '.join(parts))}</small>" if parts else ""


def _red_team(row: sqlite3.Row, back: str) -> str:
    """Legacy forced response on an open red-team item: refute (with a reason), accept or
    defer (once). Shown in the entry cell, so it stays on a narrow screen."""
    detail = json.loads(str(row["detail_json"] or "{}"))
    if row["kind"] != "question" or detail.get("source") != "red_team":
        return ""
    said = " · ".join(
        str(detail[k])
        for k in ("lens", "severity", "title")
        if detail.get(k) not in (None, "", "red_team")
    )
    head = f"<br><small class='k-label'>red team · {escape(said)}</small>" if said else ""
    if detail.get("attack"):
        head += f"<br><small>Attack: {escape(str(detail['attack']))}</small>"
    if detail.get("response"):
        note = f": {detail['response_note']}" if detail.get("response_note") else ""
        return head + f"<br><small>You answered {escape(str(detail['response']) + note)}</small>"
    if row["status"] != "open":
        return head
    hidden = f"<input type='hidden' name='next' value='{escape(back)}'>"
    act = f"/rt/{row['id']}"
    defer = (
        "<span class='k-label'>deferred once: refute or accept now</span>"
        if detail.get("defer_count", 0) >= 1
        else f"<form class='inline' method='post' action='{act}'>{hidden}"
        "<button class='k-btn k-btn-quiet k-btn-sm' name='action' value='defer'>Defer</button></form>"
    )
    return (
        head
        + "<div class='rt-act'>"
        + f"<form class='inline' method='post' action='{act}'>{hidden}"
        "<input name='note' required placeholder='Your reason' aria-label='Reason to refute'>"
        "<button class='k-btn k-btn-quiet k-btn-sm' name='action' value='refute'>Refute</button></form>"
        f"<form class='inline' method='post' action='{act}'>{hidden}"
        "<button class='k-btn k-btn-quiet k-btn-sm' name='action' value='accept'>Accept</button></form>"
        + defer
        + "</div>"
    )


def _journal_list(rows: Sequence[sqlite3.Row], back: str) -> str:
    if not rows:
        return _empty("Nothing in the journal.")
    out: list[str] = []
    for row in rows:
        actions = "".join(
            f"<form class='inline' method='post' action='/j/{row['id']}'>"
            f"<input type='hidden' name='action' value='{a}'><input type='hidden' name='next' value='{escape(back)}'>"
            f"<button class='k-btn k-btn-quiet k-btn-sm'>{a}</button></form>"
            for a in (("unarchive",) if row["status"] == "archived" else ("resolve", "archive"))
        ) + _journal_edit(row, back)
        ticker = (
            f"<a class='mono' href='/c/{quote(str(row['ticker']))}'>{escape(str(row['ticker']))}</a>"
            if row["ticker"]
            else ""
        )
        out.append(
            f"<tr id='j{row['id']}'><td>{ticker}</td><td><span class='k-chip'>{escape(str(row['kind']))}</span></td>"
            f"<td>{escape(str(row['body']))}{_decision(row)}{_red_team(row, back)}"
            f"<br><small class='k-label'>{escape(str(row['author']))} · "
            f"{escape(str(row['created_at'])[:10])} · {escape(str(row['status']))}</small></td>"
            f"<td class='hide-narrow'>{actions}</td></tr>"
        )
    return _table(["Ticker", "Kind", "Entry", ""], out)


def _tracker_gap(store: KernelStore, ticker: str | None = None) -> str:
    """One line per open position the tracker does not hold (``lifecycle.gaps``)."""
    found = {t: d for t, d in lifecycle.gaps(store).items() if ticker in (None, t)}
    return "".join(
        f"<p class='k-label'>Tracker coverage gap: the open {escape(t)} position is not in the "
        f"Portfolio Tracker (since {escape(d)}); it stays open until a recorded sale.</p>"
        for t, d in found.items()
    )


def _journal_edit(row: sqlite3.Row, back: str) -> str:
    """Reclassify, set ticker and supersede (a new entry replaces this one; the old stays)."""
    if row["status"] in {"archived", "superseded"}:
        return ""
    kinds = "".join(
        f"<option{' selected' if k == row['kind'] else ''}>{k}</option>" for k in journal.KINDS
    )

    def form(action: str, field: str, label: str) -> str:
        return (
            f"<form class='inline' method='post' action='/j/{row['id']}'>"
            f"<input type='hidden' name='action' value='{action}'><input type='hidden' name='next' value='{escape(back)}'>"
            f"{field}<button class='k-btn k-btn-quiet k-btn-sm'>{label}</button></form>"
        )

    return (
        "<details><summary class='k-label'>edit</summary>"
        + form(
            "reclassify", f"<select name='value' aria-label='Kind'>{kinds}</select>", "reclassify"
        )
        + form(
            "set_ticker",
            f"<input name='value' aria-label='Ticker' placeholder='Ticker' value='{escape(str(row['ticker'] or ''))}'>",
            "set ticker",
        )
        + form(
            "supersede",
            f"<textarea name='value' required aria-label='New text'>{escape(str(row['body']))}</textarea>",
            "supersede",
        )
        + "</details>"
    )


def journal_page(store: KernelStore) -> str:
    rows = store.journal()
    return _page(
        "Journal",
        _mast("Journal", f"{len(rows)} entries")
        + _section("Tenets", _tenets(store))
        + _section("Add", _journal_form(None, "/j"))
        + _tracker_gap(store)
        + _journal_list(rows, "/j"),
    )


def _armed(action: str, button: str, warning: str, hidden: str = "") -> str:
    """A form that asks again in the page before it posts (browser dialogs are not shown in
    every browser). The first press shows ``warning``; the second press posts."""
    return (
        f"<form class='inline' method='post' action='{escape(action)}' onsubmit=\"if "
        "(this.dataset.armed) return true; this.dataset.armed = '1'; "
        "this.querySelector('.arm').hidden = false; return false;\">"
        f"{hidden}<button class='k-btn k-btn-quiet k-btn-sm'>{escape(button)}</button>"
        f"<span class='arm k-label' role='alert' hidden>{escape(warning)} Press "
        f"{escape(button)} again to confirm. <button type='button' class='k-chip k-chip-btn' "
        'onclick="delete this.form.dataset.armed; this.parentElement.hidden = true;">'
        "Cancel</button></span></form>"
    )


def _draft_groups(store: KernelStore) -> tuple[list[list[sqlite3.Row]], int]:
    """Waiting kernel drafts by tracker fill group (a draft with no group stands alone), and
    how many drafts copied from legacy wait on ``/review`` instead."""
    groups: dict[str, list[sqlite3.Row]] = {}
    legacy = 0
    for row in sorted(drafts.pending(store), key=lambda r: int(r["id"])):
        if row["legacy_ref"] is not None:
            legacy += 1
            continue
        group = json.loads(str(row["detail_json"] or "{}")).get("group")
        groups.setdefault(str(group or f"draft:{row['id']}"), []).append(row)
    return list(groups.values()), legacy


def _drafts(store: KernelStore) -> str:
    """Legacy decision-draft actions: confirm a fill group as one decision, correct it, or
    dismiss it. Only confirm and correct make a decision."""
    groups, legacy = _draft_groups(store)
    hidden = "<input type='hidden' name='next' value='/'>"
    rows: list[str] = []
    for group in groups:
        first = group[0]
        detail = json.loads(str(first["detail_json"] or "{}"))
        amounts = [
            float(d["amount_usd"])
            for d in (json.loads(str(r["detail_json"] or "{}")) for r in group)
            if d.get("amount_usd") is not None
        ]
        amount = f"${sum(amounts):,.0f}" if amounts else ""
        asks = cast(list[object], detail.get("ambiguity") or [])
        notes = " · ".join(
            x
            for x in (
                f"{len(group)} fills" if len(group) > 1 else "",
                f"from {detail.get('source')}" if detail.get("source") else "",
                "unclear: " + "; ".join(map(str, asks)) if asks else "",
            )
            if x
        )
        act = f"/draft/{first['id']}"
        actions = "".join(
            f"<option{' selected' if a == detail.get('action') else ''}>{a}</option>"
            for a in drafts.ACTIONS
        )
        correct = (
            f"<details><summary class='k-label'>correct</summary><form class='draft-fix' "
            f"method='post' action='{act}/correct'>{hidden}"
            + _field("ticker", "Ticker", detail.get("ticker") or first["ticker"])
            + f"<select name='action' aria-label='Action'>{actions}</select>"
            + _field("amount_usd", "Amount USD", sum(amounts) if amounts else None)
            + _field("amount_pct", "Amount % of book", detail.get("amount_pct"))
            + "<textarea name='rationale' aria-label='Rationale' placeholder='Rationale'>"
            + escape(str(detail.get("rationale") or ""))
            + "</textarea><button class='k-btn k-btn-quiet k-btn-sm'>Save the corrected "
            "decision</button></form></details>"
        )
        rows.append(
            f"<tr><td class='mono'>{escape(str(detail.get('ticker') or first['ticker'] or '—'))}</td>"
            f"<td>{escape(str(detail.get('action') or '—'))} <span class='num mono'>{amount}</span></td>"
            f"<td>{escape(str(first['body']))}<br><small class='k-label'>"
            f"{escape(str(detail.get('made_at') or str(first['created_at'])[:10]))}"
            f"{' · ' + escape(notes) if notes else ''}</small>"
            f"<div class='rt-act'><form class='inline' method='post' action='{act}/confirm'>{hidden}"
            "<button class='k-btn k-btn-quiet k-btn-sm'>Confirm</button></form>"
            + _armed(
                f"{act}/dismiss",
                "Dismiss",
                "It is archived and makes no decision.",
                hidden,
            )
            + f"</div>{correct}</td></tr>"
        )
    waiting = (
        f"<p class='k-label'>{legacy} drafts copied from legacy wait on "
        "<a href='/review'>Review</a>.</p>"
        if legacy
        else ""
    )
    shown = (
        _table(["Ticker", "Call", "Draft"], rows) if rows else _empty("No decision draft waits.")
    )
    return shown + waiting


def _field(name: str, label: str, value: object) -> str:
    shown = "" if value is None else str(value)
    return (
        f"<input name='{name}' aria-label='{escape(label)}' placeholder='{escape(label)}' "
        f"value='{escape(shown)}'>"
    )


def draft_action(store: KernelStore, draft_id: int, action: str, form: dict[str, str]) -> int:
    """Confirm, correct or dismiss the fill group whose first draft is ``draft_id``."""
    group = next((g for g in _draft_groups(store)[0] if int(g[0]["id"]) == draft_id), None)
    if group is None:
        raise ValueError(f"no draft awaiting confirmation with id {draft_id}")
    ids = [int(r["id"]) for r in group]
    if action == "dismiss":
        store.begin()
        for one in ids:
            drafts.dismiss(store, one)
        store.commit()
        return draft_id
    changes: dict[str, Any] = {}
    if action == "correct":
        detail = json.loads(str(group[0]["detail_json"] or "{}"))
        if len(ids) > 1:
            totals = [json.loads(str(r["detail_json"] or "{}")).get("amount_usd") for r in group]
            detail["amount_usd"] = sum(float(t) for t in totals if t is not None)
        for key in drafts.FIELDS:
            if key not in form:
                continue
            text = form[key].strip()
            value: object = text or None
            if key in {"amount_usd", "amount_pct"} and text:
                try:
                    value = float(text.replace(",", "").lstrip("$"))
                except ValueError:
                    raise ValueError(f"{key} must be a number") from None
            if key == "ticker" and text:
                value = text.upper()
            old = detail.get(key)  # a ticker shown from the row but not in the draft is new
            if value != old and not (isinstance(old, (int, float)) and value == float(old)):
                changes[key] = value
    elif action != "confirm":
        raise ValueError(f"unknown draft action {action!r}")
    return drafts.confirm(store, ids[0], changes or None, siblings=ids[1:])


def _tenets(store: KernelStore) -> str:
    """Legacy Worldview: add a tenet, approve or reject a distilled one, revert a current one."""
    back = "<input type='hidden' name='next' value='/j'>"

    def card(row: sqlite3.Row, controls: str) -> str:
        detail = json.loads(str(row["detail_json"] or "{}"))
        sources = cast(list[object], detail.get("sources") or [])
        meta = f"{detail.get('scope')} · {'you' if row['author'] == 'owner' else 'distilled'}"
        meta += f" · from {len(sources)} notes" if sources else ""
        return (
            f"<tr><td>{escape(str(row['body']))}<br><small class='k-label'>{escape(meta)} · "
            f"{escape(str(row['created_at'])[:10])}</small></td><td>{controls}</td></tr>"
        )

    proposed = [
        card(
            r,
            f"<form class='inline' method='post' action='/tenet/{r['id']}/approve'>{back}"
            "<button class='k-btn k-btn-quiet k-btn-sm'>Approve</button></form>"
            + _armed(f"/tenet/{r['id']}/reject", "Reject", "It is retired, not adopted.", back),
        )
        for r in tenets.rows(store, "proposed")
    ]
    current = [
        card(
            r,
            _armed(
                f"/tenet/{r['id']}/revert",
                "Revert",
                "The tenet it replaced is current again; with none, it is retired.",
                back,
            ),
        )
        for r in tenets.rows(store, "current")
    ]
    add = (
        "<form class='add tenet' method='post' action='/tenet'>"
        "<textarea name='body' required aria-label='Tenet' placeholder='A belief about how you "
        "invest'></textarea><input name='scope' aria-label='Topic' placeholder='Topic (optional; "
        f"reuse one to revise)'>{back}<button class='k-btn k-btn-quiet'>Add tenet</button></form>"
    )
    return (
        "<p class='k-label'>Current tenets go into Ask and the lenses as soft priors, never "
        "as rules.</p>"
        + (
            _section("Proposed: approve to adopt", _table(["Tenet", ""], proposed))
            if proposed
            else ""
        )
        + _section(
            "Current", _table(["Tenet", ""], current) if current else _empty("No current tenet.")
        )
        + add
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
    """The newest gated artifact's dated Valuation section; a GET never computes or writes."""
    for listed in sorted(
        store.artifact_list(issuer_id), key=lambda a: str(a["created_at"]), reverse=True
    ):
        row = store.artifact_by_id(int(listed["id"]))
        _, found, rest = str(row["body_md"] if row else "").partition(valuation.HEADING)
        if found:
            text = rest.split("\n## ", 1)[0].strip()
            where = f"From the {str(listed['kind']).replace('_', ' ')} saved {str(listed['created_at'])[:10]}."
            return (
                f"<div class='prose'>{markdown(text)}</div><p class='k-label'>{escape(where)}</p>"
            )
    return _empty("No valuation stored yet (kernel value --stamp, or the next readout or brief).")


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


def _editor(ticker: str, inputs: dict[str, Any], *, open_: bool = False) -> str:
    fields = "".join(
        f"<tr><td class='mono'>{escape(k)}</td><td><input name='in:{escape(k)}' value='{escape(str(v))}' aria-label='{escape(k)}'></td></tr>"
        for k, v in sorted(inputs.items())
        if isinstance(v, (int, float, str)) and not isinstance(v, bool)
    )
    return (
        f"<details{' open' if open_ else ''}><summary class='k-label'>Edit inputs</summary><form method='post' action='/dcf/{quote(ticker)}'>"
        f"{_table(['Input', 'Value'], [fields])}"
        "<button class='k-btn k-btn-quiet' name='action' value='preview'>Preview</button> "
        "<button class='k-btn k-btn-primary' name='action' value='save'>Save as a new run</button></form></details>"
    )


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
    head = (
        f"{detail.get('engine')} run [s:{row['id']}], dated {row['observed_on']}, assumptions set "
        f"{dcf.inputs_as_of(row)}. The DCF is the owner's model, not a reported fact."
    )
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
    return (
        f"<div class='prose'>{markdown(head)}</div>"
        + "<p class='k-label'><a href='/dcf/assumptions'>Shared assumptions</a> (risk-free rate, "
        "equity premium, tax rate)"
        + (f": this run used version {escape(str(common['version']))}" if common else "")
        + "</p>"
        + _table(["Scenario", "Per share"], values)
        + (f"<p class='k-label'>Expected value weights: {escape(weighted)}</p>" if weighted else "")
        + implied
        + shown
        + editor
        + _dcf_tools(store, ticker, row, str(detail.get("engine")))
    )


def _dcf_tools(store: KernelStore, ticker: str, row: sqlite3.Row, engine: str) -> str:
    """Legacy's workbook actions: download, upload an edited copy, push to and pull from the
    Google Sheet, rebuild after a print and the assumption pass (both shown for review)."""
    base = f"/dcf/{quote(ticker)}"
    download = (
        f"<a class='k-btn k-btn-quiet k-btn-sm' href='{base}/workbook' download>"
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
        "<button class='k-btn k-btn-quiet k-btn-sm'>Upload and revalue</button></form>"
    )
    sheet = dcf_sheets.sheet_id(store, ticker)
    if sheet:
        url = f"https://docs.google.com/spreadsheets/d/{quote(sheet)}/edit"
        sheets = (
            f"<a class='k-btn k-btn-quiet k-btn-sm' href='{escape(url)}' target='_blank' "
            "rel='noopener noreferrer'>Open the Sheet</a>"
            f"<form class='inline' method='post' action='{base}/pull'>"
            "<button class='k-btn k-btn-quiet k-btn-sm'>Pull edits from the Sheet</button></form>"
            + _armed(
                f"{base}/push",
                "Push to the Sheet",
                f"This replaces the Sheet's contents with run s{row['id']}. If the Sheet was "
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
    refresh = (  # every engine but legacy_value rebuilds; the assumption pass is FCFF's
        f"<form class='inline' method='post' action='{base}/rebuild'>"
        "<button class='k-btn k-btn-quiet k-btn-sm' name='action' value='preview'>"
        "Rebuild from the latest print</button></form>"
    ) + (
        f"<form class='inline' method='post' action='{base}/assume'>"
        "<button class='k-btn k-btn-quiet k-btn-sm'>Propose assumptions (about a minute)"
        "</button></form>"
        if engine == "fcff"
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
        "<button class='k-btn k-btn-primary k-btn-sm'>Pull edits from the Sheet</button></form>"
        + _armed(
            f"{base}/push",
            "Overwrite the Sheet's edits",
            "The Sheet's current contents are replaced; Google's version history still has them.",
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
    ]
    return "<div class='prose'>" + "".join(f"<p>{_cites(x)}</p>" for x in lines) + "</div>"


_SHARED_LABELS = {
    "risk_free_rate": "Risk-free rate",
    "equity_risk_premium": "Equity risk premium",
    "tax_rate": "Tax rate",
}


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
            f"{escape(' ' + str(p['why'])) if p.get('why') else ''}</td></tr>"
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
    rows = [
        f"<tr><td class='mono'>{escape(k)}</td><td class='num'>{escape(str(inputs.get(k, '—')))}</td>"
        f"<td class='num'>{escape(_rounded(v))}</td></tr><tr class='why'><td colspan='3'>{_why(why.get(k))}</td></tr>"
        for k, v in sorted(changes.items())
    ]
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
        f"<tr><td>{escape(k.split(':', 1)[1].replace('_', ' '))}</td><td class='num'>"
        + (
            _cites(f"{_number(float(r['value']), r['unit'])} [s:{r['id']}]")
            if r["value"] is not None
            else escape(
                "unavailable: "
                + ", ".join(json.loads(r["detail_json"] or "{}").get("reason_codes", []))
            )
        )
        + "</td></tr>"
        for k, r in held["posture"].items()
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


def _pct(value: object, signed: bool = True, digits: int = 1) -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return "—"
    return f"{value:+.{digits}f}%" if signed else f"{value:.{digits}f}%"


def _grid(headers: Sequence[str], cells: Iterable[Sequence[str]]) -> str:
    """A table from cells already escaped; a cell that starts with '#' is numeric."""
    rows = [
        "<tr>"
        + "".join(f"<td class='num'>{c[1:]}</td>" if c[:1] == "#" else f"<td>{c}</td>" for c in row)
        + "</tr>"
        for row in cells
    ]
    return _table(headers, rows) if rows else _empty("None.")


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
        ("Resulting weight", f"{_pct(w['resulting_pct'], False)} ({w['zone'].replace('_', ' ')})"),
        (
            "Volatility",
            f"{_pct(w.get('vol_before_pct'), False)} → {_pct(w.get('vol_after_pct'), False)}",
        ),
        ("Sharpe change", f"{delta:+.0f} bps" if delta is not None else "—"),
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
        (
            [escape(f["label"]), f"#{f['multiplier']:.2f}", escape(f["detail"])]
            for f in fit["factors"]
        ),
    )
    trend = f", correlation {fit['corr_trend']}" if fit["corr_trend"] else ""
    partial = ", partial" if fit["partial"] else ""
    return (
        "<dl class='kv'>"
        + "".join(f"<dt>{escape(k)}</dt><dd>{escape(v or '—')}</dd>" for k, v in pairs)
        + "</dl>"
        + _empty(f"Portfolio fit {fit['fit']:.2f} ({fit['tone']}{partial}{trend}).")
        + table
    )


_SEVERITY = {"bad": "bad", "warn": "warn", "ok": "ok", "BREACH": "bad", "WARN": "warn", "OK": "ok"}


def _tone(label: str, tone: str) -> str:
    cls = f" k-pill-{_SEVERITY[tone]}" if tone in _SEVERITY else ""
    return f"<span class='k-pill{cls}'>{escape(label)}</span>"


def _risk_band(band: dict[str, Any]) -> str:
    worst = band["worst"]
    powder = band["dry_powder_pct"]
    cells = (
        (
            "Active risk share",
            _pct(band["active_risk_pct"], False),
            f"vs {_pct(band['active_weight_pct'], False)} of weight",
        ),
        (
            "1-yr 5th pct (fat tail)",
            _pct(band["tail_5th_pct"]),
            f"1st {_pct(band['tail_1st_pct'])}; normal 5th {_pct(band['normal_5th_pct'])}",
        ),
        (
            "Worst stress",
            _pct(worst["book_pct"]) if worst else "—",
            f"{worst['name']}; {band['blind_spots']} blind spot(s)" if worst else "none modeled",
        ),
        (
            "$0-tax dry powder",
            _pct(powder, False),
            "cash, sheltered and tax-loss weight" if powder is not None else "tracker unreachable",
        ),
    )
    inner = "".join(
        f"<div class='k-stat-cell'><span class='k-label'>{escape(k)}</span>"
        f"<span class='k-band-v'>{escape(v)}</span><span class='k-band-x'>{escape(x)}</span></div>"
        for k, v, x in cells
    )
    return f"<div class='k-stat-grid'>{inner}</div>"


def _risk_queue(items: Sequence[dict[str, str]]) -> str:
    rows = [
        [_tone(i["category"], i["severity"]), escape(i["headline"]), escape(i["detail"])]
        for i in items
    ]
    return _grid(["", "Action", "Why"], rows)


def _risk_triage(rows: Sequence[dict[str, Any]]) -> str:
    def mult(r: dict[str, Any]) -> str:
        if r["multiple_value"] is None:
            return "—"
        pctl = f" ({r['percentile']:.0f}th)" if r["percentile"] is not None else ""
        return f"{r['multiple']} {r['multiple_value']:.1f}x{pctl}"

    def rules(r: dict[str, Any]) -> str:
        return f" {r['broken']} broken, {r['watch']} watch" if r["broken"] or r["watch"] else ""

    cells = [
        [
            holding_link(r["ticker"]),
            "#" + _pct(r["weight_pct"], False),
            "#" + _pct(r["lookthrough_pct"], False),
            "#" + _pct(r["risk_share_pct"], False),
            "#" + escape(mult(r)),
            "#" + _pct(r["base_pct"], True, 0),
            escape(r["priced_in"] or "—"),
            _tone(r["verdict"], r["verdict"]) + escape(rules(r)),
            escape(r["zone"].replace("_", " ")),
            "#" + (f"{r['gap_pp']:+.1f}pp" if r["gap_pp"] is not None else "—"),
            escape(r["catalyst"] or "—"),
            escape("; ".join(r["reasons"]) or "—"),
        ]
        for r in rows
    ]
    headers = ["Name", "Weight", "Look-through", "Risk share", "Multiple", "DCF base",
               "Priced in", "Thesis", "Zone", "vs intent", "Catalyst", "Flags"]  # fmt: skip
    return _grid(headers, cells) + _empty(
        "vs intent reads the open target-weight sizing intent (journal kind intent); a dash means "
        "none is stored."
    )


def _risk_catalysts(rows: Sequence[dict[str, Any]]) -> str:
    if not rows:
        return _empty("No earnings date within 90 days for an active holding.")
    cells = [
        [
            escape(r["ticker"]),
            "#" + str(r["catalyst_days"]),
            escape(r["catalyst"]),
            "#" + _pct(r["weight_pct"], False),
            _tone(r["verdict"], r["verdict"]),
        ]
        for r in rows
    ]
    return _grid(["Name", "Days", "Event", "Weight", "Thesis"], cells)


def _num_fmt(value: object, spec: str) -> str:
    return format(value, spec) if isinstance(value, (int, float)) else "—"


def _move(value: object, unit: str) -> str:
    if not isinstance(value, (int, float)):
        return "—"
    return f"{value:+.0f} bps" if unit == "bps" else f"{value:+.1f}%"


_REGIME_TONE = {
    "defensive": "warn",
    "risk_on": "ok",
    "inverted": "bad",
    "contango": "ok",
    "funding_stress": "bad",
    "widening": "warn",
    "calm": "ok",
}


def _risk_regime(reg: dict[str, Any]) -> str:
    strip = _grid(
        ["Series", "Level", "1W", "1M", "3M", "As of"],
        (
            [
                escape(r["label"]),
                "#" + (f"{r['value']:.2f}" if r["value"] is not None else "unavailable"),
                *("#" + _move(r.get(k), r["unit"]) for k in ("1w", "1m", "3m")),
                escape(str(r.get("as_of") or "—")),
            ]
            for r in reg["strip"]
        ),
    )
    pills = " ".join(
        _tone(f"{label}: {value.replace('_', ' ')}", _REGIME_TONE.get(value, ""))
        for label, value in (
            ("Factor regime", reg["factor_regime"]),
            ("VIX curve", reg["vix_curve"]),
            ("Credit", reg["credit"]),
        )
    )
    curve = (
        f"2s10s {_num_fmt(reg['slope_2s10s_bps'], '+.0f')} bps, "
        f"2s30s {_num_fmt(reg['slope_2s30s_bps'], '+.0f')} bps, "
        f"10y breakeven {_num_fmt(reg['breakeven_10y_pct'], '.2f')}%, "
        f"VIX less VIX3M {_num_fmt(reg['vix_term_slope'], '+.2f')}, "
        f"HY OAS {_num_fmt(reg['hy_oas_pct'], '.2f')}% "
        f"({_num_fmt(reg['hy_oas_pctl_3y'], '.0f')}th percentile of 3 years)."
    )
    tech = _grid(
        [
            "Index / fund",
            "Held",
            "Trend",
            "vs 50d",
            "vs 200d",
            "200d slope",
            "52w DD",
            "RSI 14",
            "20d vol (1y pct)",
        ],
        (
            [
                escape(
                    t["ticker"] if t["label"] == t["ticker"] else f"{t['ticker']} · {t['label']}"
                ),
                "#" + (_pct(t["held_pct"], False) if t["held_pct"] else "—"),
                escape(t["trend"].replace("_", " ")),
                "#" + _pct(t.get("vs_50d_pct")),
                "#" + _pct(t.get("vs_200d_pct")),
                escape(str(t.get("slope_200d") or "—")),
                "#" + _pct(t.get("drawdown_52w_pct")),
                "#" + _num_fmt(t.get("rsi_14"), ".0f"),
                "#"
                + f"{_pct(t.get('vol_20d_pct'), False)} ({_num_fmt(t.get('vol_1y_pctl'), '.0f')})",
            ]
            for t in reg["technical"]
        ),
    )
    spreads = _grid(
        ["Spread", "1W", "1M", "3M"],
        (
            [escape(r["label"]), *("#" + _move(r[k], "pct") for k in ("1w", "1m", "3m"))]
            if not r["missing"]
            else [escape(r["label"]), escape(f"no closes for {', '.join(r['missing'])}"), "", ""]
            for r in reg["spreads"]
        ),
    )
    return f"<p>{pills}</p>" + _empty(f"{reg['summary']} {curve}") + strip + tech + spreads


def _x(value: object) -> str:
    return f"{value:.1f}x" if isinstance(value, (int, float)) else "—"


def _risk_duration(dur: dict[str, Any]) -> str:
    t = dur["tiers_pct"]
    summary = (
        f"Book harmonic P/E {_x(dur['book_pe'])}, active {_x(dur['active_pe'])}, median active "
        f"PEG {_x(dur['median_peg'])}. Weight >25x {t['gt_25x']:.1f}%, 15-25x {t['15_25x']:.1f}%, "
        f"<15x {t['lt_15x']:.1f}%, cash {t['cash']:.1f}% (zero duration). "
        f"Five turns off every >25x name: {_pct(dur['pe_compression_pct'])} of NAV."
    )
    cells = [
        [
            escape(r["ticker"]),
            escape(r["sleeve"]),
            "#" + _pct(r["weight_pct"], False),
            "#" + escape(f"{r['metric']} {_x(r['value'])}" if r["value"] is not None else r["metric"]),
            *("#" + _x(r[k]) for k in ("forward_pe", "trailing_pe", "peg", "ev_to_fcf", "price_to_sales")),
            "#" + _pct(r["revenue_growth_pct"], True, 0),
            "#" + _pct(r["base_pct"], True, 0),
            "#" + _pct(r["bear_pct"], True, 0),
            escape(r["reason"]),
            _cites(r["cite"] or ""),
        ]
        for r in dur["rows"]
    ]  # fmt: skip
    headers = ["Name", "Sleeve", "Weight", "Primary", "Fwd P/E", "Trl P/E", "PEG", "EV/FCF",
               "P/S", "Rev growth", "DCF base", "DCF bear", "Why", ""]  # fmt: skip
    return _empty(summary) + _grid(headers, cells)


def _risk_clusters(groups: Sequence[dict[str, Any]]) -> str:
    cells = [
        [
            escape(g["cluster"]),
            escape(g["driver"]),
            "#" + _pct(g["weight_pct"], False),
            "#" + _pct(g["bear_nav_pct"]),
            escape(g["basis"]),
            escape(", ".join(t for t, _ in g["members"])),
        ]
        for g in groups
    ]
    return _grid(["Cluster", "Driver", "Weight", "Bear NAV hit", "Basis", "Members"], cells)


def _risk_stresses(stress: dict[str, Any]) -> str:
    forward = _grid(
        ["Stress", "NAV", "Basis"],
        (
            [escape(f["name"]), "#" + _pct(f["nav_pct"]), escape(f["basis"])]
            for f in stress["forward"]
        ),
    )
    hybrid = _grid(
        ["Stress", "Kind", "Book", "Offset", "Hit", "Analog", "Modeled", ""],
        (
            [
                escape(r["name"]),
                escape(r["kind"]),
                "#" + _pct(r["book_pct"], True, 2),
                "#" + _pct(r["offset_pct"], True, 2),
                escape(r["hit"]),
                escape(r["analog"]),
                "#" + _pct(r["modeled_pct"], False),
                _tone("blind spot", "bad") if r["blind_spot"] else "",
            ]
            for r in stress["hybrid"]
        ),
    )
    return (
        "<h3 class='k-label'>Forward stress matrix</h3>"
        + forward
        + "<h3 class='k-label'>Structural and macro stresses with offsets</h3>"
        + hybrid
        + _empty("Blind spot: a hit of 8% of NAV or more with under 1% of stabilizer offset.")
    )


def _risk_geography(geo: dict[str, Any]) -> str:
    def shares(items: dict[str, float]) -> str:
        return ", ".join(f"{k} {v:.1f}%" for k, v in items.items()) or "none"

    names = _grid(
        ["Name", "Fiscal year", "Currency", "Mix", ""],
        (
            [
                escape(t),
                escape(str(m["period_end"])),
                escape(m["currency"] or "—"),
                escape(", ".join(f"{a} {v * 100:.0f}%" for a, v in m["shares"].items())),
                _cites(" ".join(m["cites"])),
            ]
            for t, m in sorted(geo["names"].items())
        ),
    )
    baskets = _grid(
        ["Fund", "Held", "Snapshot", "Covered", "Top countries"],
        (
            [
                escape(b["ticker"]),
                "#" + _pct(b["held_pct"], False),
                escape(str(b["as_of"] or "none stored")),
                "#" + _pct(b["covered_pct"], False),
                escape(", ".join(f"{c} {v:.0f}%" for c, v in b["countries"]) or "—"),
            ]
            for b in geo["baskets"]
        ),
    )
    gap = "; ".join(f"{t}: {why}" for t, why in sorted(geo["unattributed"].items()))
    return (
        _empty(
            f"Active book by revenue area (% of the whole book): {shares(geo['shares_pct'])}. "
            f"By currency: {shares(geo['currencies_pct'])}. "
            f"Unattributed active weight {geo['unattributed_pct']:.1f}%"
            + (f" ({gap})." if gap else ".")
        )
        + names
        + baskets
    )


def _tax_ladder(tax: dict[str, Any]) -> str:
    if not tax["available"]:
        return _empty(f"Tax funding ladder unavailable: {tax['reason']}.")
    out = ""
    for tier, items in tax["tiers"].items():
        cells = [
            [
                escape(i["ticker"]),
                "#" + _pct(i["weight_pct"], False),
                "#" + (_pct(i["trim_fraction"] * 100, False, 0) if "trim_fraction" in i else "—"),
                "#" + "${:.0f} to {:.0f}".format(*i["per_1k"]),
                "#" + (str(i["days_until_lt"]) if i.get("days_until_lt") is not None else "—"),
                escape(
                    "; ".join(
                        [*i.get("reasons", []), *["wash-sale risk"][: i.get("wash_sale_risk", 0)]]
                    )
                ),
            ]
            for i in items
        ]
        headers = ["Name", "Weight", "Trim", "Tax per $1k raised", "Days to LT", "Notes"]
        out += f"<h3 class='k-label'>{escape(tier.replace('_', ' '))}</h3>" + _grid(headers, cells)
    warn = _tone("default tax rates", "warn") if tax.get("profile_default") else ""
    return out + f"<p>{warn}</p>" + _empty(tax["profile"] + " " + " ".join(tax["notes"]))


def risk_page(store: KernelStore, root: Path, query: dict[str, str]) -> str:
    """Positioning & Risk: the headline band, triage and catalyst queues, the tactical regime,
    margin of safety, equity duration, failure-mode clusters and stresses, crises, macro
    shocks, risk share, look-through, revenue geography, the tax funding ladder, the rotation
    queue and what-if at a weight with its fit. Ratios only."""
    day = dt.date.today().isoformat()
    got = risk.report(store, day, root, tracker=os.environ.get("PORTFOLIO_TRACKER_URL"))
    mos, dd, macro = got["margin_of_safety"], got["down_days"], got["macro"]
    share, look, rot = got["risk_share"], got["look_through"], got["rotation"]
    active = mos["active"]
    chips = " ".join(
        f"<span class='k-chip'>{escape(k)} {_pct(v, False)}</span>"
        for k, v in got["sleeves"].items()
    )
    passive = [
        [
            escape(r["label"]),
            "#" + _pct(r["held_pct"], False),
            "#"
            + (
                f"{r['pe']:.1f} {'fwd' if r['basis'] == 'forward_pe' else 'ttm'}"
                if r["pe"]
                else "—"
            ),
            "#" + _pct(r["ey_pct"], False, 2),
            "#" + _pct(r["erp_pct"], True, 2),
            "#" + _pct(r["real_erp_pct"], True, 2),
            _cites(r["cite"] or ""),
        ]
        for r in mos["passive"]
    ]
    passive.append(
        [
            "Active book: weighted DCF expected upside",
            "#" + _pct(active["weight_pct"], False),
            f"modeled {_pct(active['modeled_pct'], False)}",
            "#" + _pct(active["expected_upside_pct"]),
            f"#vs SPY EY {_pct(active['spread_vs_spy_ey_pp'], True, 2)}",
            f"#bear {_pct(active['bear_pct'])}",
            _cites(" ".join(u["cite"] for u in active["names"].values())),
        ]
    )
    rates = (
        f"10-year {_pct(mos['us_10y_pct'], False, 2)}, TIPS {_pct(mos['tips_10y_pct'], False, 2)}, "
        f"cash real yield {_pct(mos['cash_real_yield_pct'], True, 2)}."
    )
    crises = [
        [
            escape(c["label"]),
            f"<span class='nowrap'>{c['start']} → {c['end']}</span>",
            "#" + _pct(c.get("book_pct")) if c["available"] else escape(c["reason"]),
            "#" + _pct(c.get("spy_pct")),
            "#" + _pct(c.get("qqq_pct")),
            "#" + (f"{c['spread_bps']:+d} bps" if c["available"] else "—"),
            "#" + _pct(c.get("coverage_pct"), False),
            escape(", ".join(f"{w['ticker']} {w['return_pct']:+.0f}%" for w in c.get("worst", []))),
        ]
        for c in got["crises"]
    ]
    down = (
        _empty(
            f"{dd['stress_days']} worst-decile SPY days (SPY at or below {dd['spy_cutoff_pct']:+.2f}%)."
        )
        + _grid(
            ["", *dd["tickers"]],
            (
                [escape(t), *(f"#{v:.2f}" for v in row)]
                for t, row in zip(dd["tickers"], dd["matrix"], strict=True)
            ),
        )
        if dd["available"]
        else _empty(dd["reason"])
    )

    def names(items: Sequence[dict[str, Any]]) -> str:
        return escape(", ".join(f"{i['ticker']} {i['book_pct']:+.2f}%" for i in items))

    shocks = [
        [
            escape(m["title"]),
            "#" + _pct(m["book_pct"], True, 2),
            "#" + _pct(m["modeled_weight_pct"], False),
            names(m["detractors"]),
            names(m["offsets"]),
        ]
        for m in macro["scenarios"]
    ]
    shares = (
        _empty(
            f"Book volatility {_pct(share['book_vol_pct'], False)}, shrinkage "
            f"{share['shrinkage']:.2f}, {share['observations']} days to {share['prices_through']}."
        )
        + _grid(
            ["Name", "Weight", "Risk share", "Marginal vol", "Corr. to book"],
            (
                [
                    escape(r["ticker"]),
                    "#" + _pct(r["weight_pct"], False),
                    "#" + _pct(r["risk_share_pct"], False),
                    "#" + _pct(r["marginal_vol_pct"], False),
                    f"#{r['corr_to_book']:.2f}",
                ]
                for r in share["rows"]
            ),
        )
        if share["available"]
        else _empty(share["reason"])
    )
    through = _grid(
        ["Name", "Direct", "Via ETFs"],
        (
            [
                escape(r["ticker"]),
                "#" + _pct(r["direct_pct"], False, 2),
                "#" + _pct(r["via_etf_pct"], False, 2),
            ]
            for r in look["overlap"]
        ),
    ) + _empty(f"ETFs without stored constituents: {', '.join(look['etfs_missing']) or 'none'}.")
    weak = [
        [
            escape(r["ticker"]),
            "#" + _pct(r["weight_pct"], False),
            escape(str(r["case"] or "no verdict")),
            "#" + (_pct(r["upside"]["base_pct"]) if r["upside"] else "no DCF"),
        ]
        for r in rot["weakest"]
    ]
    best = [
        [
            escape(r["ticker"]),
            escape(r["list"]),
            "#" + _pct(r["upside"]["expected_pct"]),
            "#" + _pct(r["upside"]["bear_pct"]),
            "#" + _pct(r["upside"]["bull_pct"]),
            _cites(r["upside"]["cite"]),
        ]
        for r in rot["best_unheld"]
    ]
    ticker, raw_weight = query.get("t", "").strip().upper(), query.get("w", "5")
    funding = query.get("f", "new_cash") if query.get("f") in risk.FUNDING else "new_cash"
    funds = "".join(
        f"<option value='{k}'{' selected' if k == funding else ''}>{k.replace('_', ' ')}</option>"
        for k in risk.FUNDING
    )
    options = "".join(
        f"<option value='{w}'{' selected' if str(w) == raw_weight else ''}>{w}%</option>"
        for w in risk.WHAT_IF_PRESETS
    )
    form = (
        "<form class='inline' method='get' action='/risk'>"
        f"<input name='t' placeholder='Ticker' aria-label='Ticker' value='{escape(ticker)}' required>"
        f"<select name='w' aria-label='Weight'>{options}</select>"
        f"<select name='f' aria-label='Funding'>{funds}</select>"
        "<button class='k-btn k-btn-quiet k-btn-sm'>What if</button></form>"
    ) + (_what_if(store, ticker, raw_weight, day, funding) if ticker else "")
    series = ", ".join(macro["series_stored"]) or "none"
    return _page(
        "Risk",
        _mast("Positioning & risk", f"weights as of {got['as_of'] or 'none'}")
        + f"<p>{chips}</p>"
        + _risk_band(got["band"])
        + _section("Triage queue", _risk_queue(got["queue"]))
        + _section("Holding triage", _risk_triage(got["triage"]))
        + _section("Catalyst queue (90 days)", _risk_catalysts(got["catalysts"]))
        + _section("Tactical regime", _risk_regime(got["regime"]))
        + _section(
            "Margin of safety",
            _empty(rates)
            + _grid(
                ["Sleeve", "Held", "P/E", "Earnings yield", "ERP vs 10y", "Real ERP", ""], passive
            ),
        )
        + _section("Equity duration and multiples", _risk_duration(got["duration"]))
        + _section("Failure-mode clusters", _risk_clusters(got["clusters"]))
        + _section("Stress tests", _risk_stresses(got["stresses"]))
        + _section(
            "Crisis replays",
            _grid(["Window", "Dates", "Book", "SPY", "QQQ", "Spread", "Covered", "Worst"], crises),
        )
        + _section("Down-day correlation", down)
        + _section(
            "Macro shocks",
            _grid(["Scenario", "Book", "Modeled", "Detractors", "Offsets"], shocks)
            + _empty(
                f"Macro series stored: {series}. No qualified beta: {', '.join(macro['unmodeled']) or 'none'}."
            ),
        )
        + _section("Risk share", shares)
        + _section("ETF look-through", through)
        + _section("Revenue geography and currency", _risk_geography(got["geography"]))
        + _section("Tax funding ladder", _tax_ladder(got["tax"]))
        + _section(
            "Rotation queue",
            _grid(["Weakest held", "Weight", "Case", "DCF base upside"], weak)
            + _grid(["Best unheld", "List", "Expected", "Bear", "Bull", ""], best),
        )
        + _section("What if", form),
    )


def _owner_list(store: KernelStore, name: str, root: Path) -> str:
    rows = roster.owner_list(store, name, root)
    hidden = f"<input type='hidden' name='list' value='{name}'><input type='hidden' name='next' value='/'>"
    fits = name == "evaluation"
    body = [
        f"<tr><td><a class='mono' href='/c/{quote(r['ticker'])}'>{escape(r['ticker'])}</a></td>"
        f"<td>{escape(str(r['note'] or ''))}</td><td class='num'>{escape(str(r['added_at'] or '')[:10])}</td>"
        + (_fit_cell(store, r["ticker"]) if fits else "")
        + (
            f"<td><form class='inline' method='post' action='/l/remove'>{hidden}"
            f"<input type='hidden' name='ticker' value='{escape(r['ticker'])}'>"
            "<button class='k-btn k-btn-quiet k-btn-sm'>remove</button></form></td>"
            if r["source"] == "kernel"
            else "<td><span class='k-chip'>thesis file</span></td>"
        )
        + "</tr>"
        for r in rows
    ]
    add = (
        f"<form class='inline' method='post' action='/l/add'>{hidden}"
        "<input name='ticker' placeholder='Ticker' aria-label='Ticker' required>"
        "<input name='note' placeholder='Note' aria-label='Note'>"
        "<button class='k-btn k-btn-quiet k-btn-sm'>Add</button></form>"
    )
    heads = ["Ticker", "Note", "Added", *(["Fit"] if fits else []), ""]
    return (_table(heads, body) if body else _empty("The list is empty.")) + add


def _fit_cell(store: KernelStore, ticker: str) -> str:
    """The stored daily fit (``risk.save_fits``; legacy cockpit Fit column), factors on hover."""
    found = store.series(f"{risk.FIT}{ticker.upper()}", latest_only=True)
    if not found or found[-1]["value"] is None:
        return "<td class='num'>—</td>"
    row = found[-1]
    got = json.loads(row["detail_json"] or "{}")
    why = " x ".join(
        f"{f['label']} {f['multiplier']:.2f} ({f['detail']})" for f in got.get("factors", [])
    )
    partial = " partial" if got.get("partial") else ""
    return (
        f"<td class='num' title='{escape(why)} · {escape(str(row['observed_on']))}'>"
        f"{float(row['value']):.2f} <small class='k-label'>{escape(str(got.get('tone', '')))}"
        f"{partial}</small></td>"
    )


def _journal_form(ticker: str | None, back: str) -> str:
    """A note, question or decision; kind ``intent`` also takes legacy's sizing fields."""
    kinds = "".join(f"<option value='{k}'>{k}</option>" for k in journal.KINDS)
    return (
        "<form class='add' method='post' action='/j'>"
        f"<input name='ticker' placeholder='Ticker' value='{escape(ticker or '')}' aria-label='Ticker'>"
        f"<select name='kind' aria-label='Kind'>{kinds}</select>"
        "<textarea name='body' placeholder='Note, question or decision' aria-label='Entry'></textarea>"
        f"<input type='hidden' name='next' value='{escape(back)}'>"
        "<button class='k-btn k-btn-primary'>Add</button>"
        "<div class='intent-fields'><label class='k-label'>Target weight % <input "
        "name='target_weight_pct' type='number' min='0' max='100' step='0.01'></label>"
        "<label class='k-label'>Conviction 1-5 <input name='conviction' type='number' min='1' "
        "max='5' step='1'></label><span class='k-label'>A new intent supersedes the open one "
        "of the same kind.</span></div></form>"
    )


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
    pull: Callable[[KernelStore, str], object] | None = None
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


# --- review: keep or discard legacy data before cutover (review.py) -------------------------

# Saves a mark without a page load and keeps the counts current. Without it the form posts.
_ANCHOR_JS = r"""
(function () {
  var box = document.querySelector('[data-anchor-artifact]');
  var form = document.querySelector('form.anchor-add');
  if (!box || !form) return;
  var field = function (name) { return form.elements.namedItem(name); };
  var block = function (node) {
    var el = node.nodeType === 1 ? node : node.parentElement;
    return el && box.contains(el) ? el.closest('p,li,h1,h2,h3,h4') : null;
  };
  var timer = 0;
  var grab = function () {
    var sel = window.getSelection();
    if (!sel || sel.isCollapsed || !sel.rangeCount) return;
    var range = sel.getRangeAt(0);
    if (!box.contains(range.commonAncestorContainer)) return;
    var quote = sel.toString().replace(/\s+/g, ' ').trim();
    var a = block(range.startContainer), b = block(range.endContainer);
    if (!quote || !a || !b || a.closest('.anchor-note') || b.closest('.anchor-note')) return;
    var pre = document.createRange();
    pre.selectNodeContents(a);
    pre.setEnd(range.startContainer, range.startOffset);
    var post = document.createRange();
    post.selectNodeContents(b);
    post.setStart(range.endContainer, range.endOffset);
    var heading = '';
    for (var n = a.closest('ul') || a; n; n = n.previousElementSibling) {
      if (/^H[1-4]$/.test(n.tagName)) { heading = n.textContent; break; }
    }
    field('quote').value = quote;
    field('before').value = pre.toString().slice(-120);
    field('after').value = post.toString().slice(0, 120);
    field('section').value = heading;
    field('next').value = location.pathname;
    form.querySelector('.anchor-quote').textContent = quote.slice(0, 200);
    form.hidden = false;
  };
  document.addEventListener('selectionchange', function () {
    clearTimeout(timer);
    timer = setTimeout(grab, 250);
  });
})();
"""

_REVIEW_JS = r"""
(() => {
  const form = document.getElementById('rv'), say = document.getElementById('rv-say');
  if (!form || !window.fetch) return;
  const boxes = () => form.querySelectorAll('.rv-row input[type=checkbox]:not(:disabled)');
  const count = () => {
    for (const out of document.querySelectorAll('[data-count]')) {
      const scope = out.dataset.count ? `section[data-category='${out.dataset.count}'] ` : '';
      const rows = [...document.querySelectorAll(scope + '.rv-row')];
      out.textContent = `${rows.filter(r => r.dataset.mark).length} of ${rows.length} decided`;
    }
    const ready = document.querySelectorAll('.rv-row:not([data-mark=""]):not([data-locked])');
    document.getElementById('rv-apply-n').textContent = ready.length;
    document.getElementById('rv-apply').disabled = !ready.length;
    const picked = [...boxes()].filter(b => b.checked).length;
    document.getElementById('rv-sel').textContent = `${picked} selected`;
  };
  form.addEventListener('change', count);
  form.addEventListener('submit', async (event) => {
    const button = event.submitter;
    if (!button) return;
    event.preventDefault();
    const body = new URLSearchParams();
    body.set(button.name, button.value);
    if (button.name === 'choice') {
      for (const box of boxes()) if (box.checked) body.set(box.name, '1');
    }
    say.textContent = 'Saving...';
    try {
      const answer = await fetch(form.action, {method: 'POST', body, headers: {'X-Review': 'fetch'}});
      if (!answer.ok) throw new Error(await answer.text());
      const done = await answer.json();
      for (const [key, choice] of Object.entries(done.marks)) {
        const row = form.querySelector(`.rv-row[data-key="${CSS.escape(key)}"]`);
        if (!row) continue;
        row.dataset.mark = choice || '';
        for (const pick of row.querySelectorAll('.rv-pick button')) {
          const on = pick.value.endsWith('|' + choice);
          pick.classList.toggle('is-on', on);
          pick.setAttribute('aria-pressed', String(on));
        }
        row.querySelector('input[type=checkbox]').checked = false;
      }
      for (const all of form.querySelectorAll('[data-select-all]')) all.checked = false;
      const n = Object.keys(done.marks).length, locked = done.locked.length;
      say.textContent = `Saved ${n} mark${n === 1 ? '' : 's'}.` +
        (locked ? ` ${locked} already applied, not changed.` : '');
    } catch (error) {
      say.textContent = 'Not saved: ' + error.message;
    }
    count();
  });
  for (const all of form.querySelectorAll('[data-select-all]')) {
    all.addEventListener('change', () => {
      const scope = `section[data-category='${all.dataset.selectAll}'] `;
      for (const box of form.querySelectorAll(scope + '.rv-row input[type=checkbox]:not(:disabled)')) {
        box.checked = all.checked;
      }
      count();
    });
  }
  const only = document.getElementById('rv-only');
  only.addEventListener('click', () => {
    const on = document.getElementById('rv-list').classList.toggle('rv-only');
    only.classList.toggle('is-on', on);
    only.setAttribute('aria-pressed', String(on));
  });
  count();
})();
"""


def _review_row(item: dict[str, Any]) -> str:
    key, mark = str(item["key"]), str(item.get("mark") or "")
    applied = bool(item.get("applied_at"))
    labels = {"keep": "Confirm" if item["category"] == "drafts" else "Keep", "discard": "Discard"}
    name = escape(str(item["title"]))
    link = str(item.get("link") or "")
    title = (
        f"<a href='{escape(link)}'>{name}</a>"
        if (link.startswith("/") and not link.startswith("//")) or link.startswith("https://")
        else name
    )
    tags = cast(list[str], item.get("flags") or [])
    flags = "".join(f"<span class='k-chip'>{escape(str(f))}</span>" for f in tags)
    outcome = cast(dict[str, Any], item.get("outcome") or {})
    if applied:
        pick = (
            f"<span class='k-pill k-pill-accent'>{escape(labels.get(mark, mark))}: applied</span>"
        )
    else:
        pick = "".join(
            f"<button class='k-chip k-chip-btn{' is-on' if mark == c else ''}' name='pick' "
            f"value='{escape(key)}|{c}' aria-pressed='{str(mark == c).lower()}'>{labels[c]}</button>"
            for c in review.CHOICES
        )
    note = (
        f"<p class='k-label'>Apply failed: {escape(str(outcome['error']))}</p>"
        if outcome.get("error")
        else f"<p class='k-label'>{escape(str(outcome.get('done') or ''))}</p>"
        if applied
        else ""
    )
    return (
        f"<div class='rv-row' data-key='{escape(key)}' data-mark='{escape(mark)}'"
        f"{' data-locked' if applied else ''}><input type='checkbox' name='sel:{escape(key)}' "
        f"value='1' aria-label='Select {name}'{' disabled' if applied else ''}>"
        f"<div class='rv-what'><div class='rv-head'><strong class='mono'>{title}</strong>{flags}"
        f"<span class='k-label mono'>{escape(str(item.get('date') or ''))}</span></div>"
        f"<p>{escape(str(item.get('summary') or ''))}</p>{note}</div>"
        f"<div class='rv-pick'>{pick}</div></div>"
    )


def review_page(store: KernelStore) -> str:
    """Every item to keep or discard, by category, with one-click and batch marks."""
    found = review.items(store)
    if not found:
        return _page(
            "Review",
            _mast("Keep or discard", "Review")
            + _empty("Nothing to review yet. Run kernel review load --legacy-db <path> first."),
        )
    decided, total = review.progress(found)
    ready = sum(1 for i in found if i.get("mark") and not i.get("applied_at"))
    sections: list[str] = []
    for category, (heading, keep, discard) in review.CATEGORIES.items():
        rows = [i for i in found if i["category"] == category]
        done, count = review.progress(rows)
        select = (
            f"<label class='k-label'><input type='checkbox' data-select-all='{category}'> "
            "Select all</label>"
            if rows
            else ""
        )
        sections.append(
            f"<section data-category='{category}'><div class='rv-head'>"
            f"<h2 class='k-section-title'>{escape(heading)}</h2>"
            f"<span class='k-label' data-count='{category}'>{done} of {count} decided</span>"
            f"{select}</div><p class='k-label'>{escape(keep)} {escape(discard)}</p>"
            + ("".join(_review_row(i) for i in rows) or _empty("Nothing here."))
            + "</section>"
        )
    bar = (
        "<div class='rv-bar k-toolbar'><span class='k-label' id='rv-sel'>0 selected</span>"
        + "".join(
            f"<button class='k-btn k-btn-quiet k-btn-sm' name='choice' value='{v}'>{label}</button>"
            for v, label in (
                ("keep", "Keep selected"),
                ("discard", "Discard selected"),
                ("clear", "Clear selected"),
            )
        )
        + "<button type='button' class='k-chip k-chip-btn' id='rv-only' aria-pressed='false'>"
        "Undecided only</button><span class='k-label' role='status' aria-live='polite' "
        "id='rv-say'></span></div>"
    )
    apply = (
        # An in-page confirm step: browser dialogs are not shown in every browser.
        "<form method='post' action='/review/apply' onsubmit=\"if (this.dataset.armed) return "
        "true; this.dataset.armed = '1'; this.querySelector('.rv-arm').hidden = false; return "
        "false;\"><button class='k-btn k-btn-primary' "
        f"id='rv-apply'{'' if ready else ' disabled'}>Apply <span id='rv-apply-n'>{ready}</span>"
        " marked</button> <span class='rv-arm k-label' role='alert' hidden>An applied item "
        "cannot change. Press Apply again to confirm. <button type='button' class='k-chip "
        "k-chip-btn' onclick=\"delete this.form.dataset.armed; this.parentElement.hidden = "
        'true;">Cancel</button></span></form>'
    )
    return _page(
        "Review",
        _mast("Keep or discard", "Review")
        + f"<div class='rv-head'><span class='k-label' data-count=''>{decided} of {total} "
        "decided</span></div><p>Mark each item. A mark saves at once, and you can change it "
        "until you press Apply. Apply runs the marked items only; unmarked items stay open.</p>"
        + apply
        + f"<form id='rv' method='post' action='/review/mark'>{bar}<div id='rv-list'>"
        + "".join(sections)
        + f"</div></form><script>{_REVIEW_JS}</script>",
    )


def review_mark(store: KernelStore, form: dict[str, str]) -> dict[str, Any]:
    """One row's pick (``pick=<key>|<choice>``) or a batch (``choice`` and ``sel:<key>``)."""
    if "pick" in form:
        key, _, choice = form["pick"].rpartition("|")
        keys = [key]
    else:
        choice = form.get("choice", "")
        keys = [k[4:] for k in form if k.startswith("sel:")]
        if not keys:
            raise ValueError("select at least one item")
    return review.mark(store, keys, None if choice == "clear" else choice)


# --- server ----------------------------------------------------------------------------------


_FORM_LIMIT = 64_000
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
        return name, dcf.export_sheet(row, Path(tmp) / name).read_bytes()


def import_workbook(store: KernelStore, ticker: str, filename: str, data: bytes) -> object:
    """Save an uploaded workbook's Inputs as a new run, once its header names ``ticker``."""
    from openpyxl import load_workbook

    safe = re.sub(r"[^A-Za-z0-9._-]", "_", Path(filename).name)[:80] or "upload.xlsx"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        path = Path(tmp) / safe
        path.write_bytes(data)
        try:
            book = load_workbook(path, read_only=True)
            header = str(book["Inputs"].cell(1, 3).value or "")
            book.close()
        except Exception as error:  # not an xlsx, or no Inputs sheet
            raise ValueError(f"not a kernel DCF workbook ({type(error).__name__})") from None
        if header.split(" ", 1)[0] != ticker:
            raise ValueError(
                f"this workbook is for {header.split(' ', 1)[0] or 'no ticker'}, not {ticker}"
            )
        row = dcf.import_sheet(store, ticker, path, on=dt.date.today().isoformat())
    store.commit()
    return row


PRIVATE_ORIGIN_ENV = "EARNINGS_SUMMARY_PRIVATE_BASE_URL"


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
    db: Path, root: Path, since: str, port: int, tools: Tools | None = None
) -> type[BaseHTTPRequestHandler]:
    origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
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
                "default-src 'self'; img-src 'self' data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'none'",
            )
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _with_store(self, render: Callable[[KernelStore], str]) -> None:
            store = KernelStore.open(db)
            try:
                html = render(store)
                self._send(HTTPStatus.OK, html.encode(), "text/html; charset=utf-8")
            except NotFoundError as missing:
                self._send(
                    HTTPStatus.NOT_FOUND,
                    _page("Not found", _empty(f"Not found: {missing}")).encode(),
                    "text/html; charset=utf-8",
                )
            finally:
                store.close()

        def do_GET(self) -> None:
            path = urlsplit(self.path).path.rstrip("/") or "/"
            parts = path.strip("/").split("/")
            if path == "/":
                self._with_store(lambda s: today(s, since, root))
            elif parts[0] == "c" and len(parts) == 2:
                self._with_store(lambda s: company(s, parts[1].upper(), root))
            elif parts[0] == "s" and len(parts) == 2:
                self._with_store(lambda s: source(s, parts[1]))
            elif parts[0] == "r" and len(parts) == 2 and parts[1].isdigit():
                self._with_store(lambda s: artifact_page(s, int(parts[1])))
            elif path == "/j":
                self._with_store(journal_page)
            elif path == "/review":
                self._with_store(review_page)
            elif path == "/p":
                self._with_store(portfolio_page)
            elif path == "/risk":
                query = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
                self._with_store(lambda s: risk_page(s, root, query))
            elif parts[0] == "a" and len(parts) <= 2:
                cid = int(parts[1]) if len(parts) == 2 and parts[1].isdigit() else None
                self._with_store(lambda s: ask_history(s, cid))
            elif parts[0] == "b" and len(parts) == 2 and _SHA.fullmatch(parts[1]):
                self._bytes(parts[1])
            elif path == "/dcf/assumptions":
                self._with_store(shared_page)
            elif len(parts) == 3 and parts[0] == "dcf" and parts[2] == "workbook":
                self._workbook(parts[1].upper())
            elif path == "/healthz":
                status, said = health(db)
                self._send(status, json.dumps(said).encode(), "application/json")
            else:
                self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")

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
            guessed = mimetypes.guess_type(str(doc["url"] or ""))[0] or "application/octet-stream"
            if guessed == "text/html":
                guessed = "text/plain; charset=utf-8"  # stored issuer HTML is shown, never run
            self._send(HTTPStatus.OK, path.read_bytes(), guessed, {"Content-Disposition": "inline"})

        def do_POST(self) -> None:
            origin = self.headers.get("Origin")
            if (origin and origin not in origins) or self.headers.get(
                "Sec-Fetch-Site"
            ) == "cross-site":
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
            if not back.startswith("/") or back.startswith("//"):
                back = "/"
            path = urlsplit(self.path).path.strip("/").split("/")
            store = KernelStore.open(db)
            try:
                if path == ["review", "mark"]:
                    done = review_mark(store, form)
                    if self.headers.get("X-Review") == "fetch":
                        self._send(HTTPStatus.OK, json.dumps(done).encode(), "application/json")
                        return
                    back = "/review"
                elif path == ["review", "apply"]:
                    review.apply(store)
                    back = "/review"
                elif path == ["comment"]:
                    given = form.get("artifact_id", "")
                    made_on = store.artifact_by_id(int(given)) if given.isdigit() else None
                    if made_on is None:
                        raise ValueError("comment on a readout or memo")
                    journal.comment(
                        store,
                        ticker=made_on["ticker"],
                        body=form.get("body", ""),
                        at=journal.anchor(
                            quote=form.get("quote"),
                            before=form.get("before"),
                            after=form.get("after"),
                            section=form.get("section"),
                            artifact_id=int(made_on["id"]),
                            artifact_kind=str(made_on["kind"]),
                        ),
                    )
                elif len(path) == 3 and path[0] == "fact" and path[1].isdigit():
                    if path[2] != "override":
                        raise ValueError(f"unknown fact action {path[2]!r}")
                    facts.override(
                        store, int(path[1]), form.get("action", ""), form.get("reason", "")
                    )
                    back = f"/s/f{path[1]}"
                elif len(path) == 3 and path[0] == "c" and path[2] == "upload":
                    doc_id = upload_document(store, path[1].upper(), form, files.get("document"))
                    back = f"/s/d{doc_id}"
                elif path == ["j"] and form.get("kind") == "intent":
                    journal.intent(
                        store,
                        ticker=form.get("ticker", ""),
                        values={
                            k: float(form[k]) if form.get(k) else None
                            for k in journal.INTENT_FIELDS
                        },
                        body=form.get("body", ""),
                    )
                elif path == ["j"]:
                    journal.add(
                        store,
                        body=form.get("body", ""),
                        kind=form.get("kind", "observation"),
                        ticker=form.get("ticker") or None,
                    )
                elif len(path) == 2 and path[0] == "l" and path[1] in {"add", "remove"}:
                    roster.change(
                        store,
                        form.get("list", ""),
                        form.get("ticker", ""),
                        add=path[1] == "add",
                        note=form.get("note") or None,
                    )
                elif len(path) == 3 and path[0] == "alert" and path[1].isdigit():
                    store.begin()
                    store.resolve_alert(
                        int(path[1]), dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
                    )
                    store.commit()
                elif path == ["a"]:
                    if kit.ask is None:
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
                    cid = kit.ask(store, ticker, question, follow)
                    back = f"/a/{cid}" if cid is not None else "/a"
                elif len(path) == 3 and path[0] == "draft" and path[1].isdigit():
                    draft_action(store, int(path[1]), path[2], form)
                elif len(path) == 2 and path[0] == "rt" and path[1].isdigit():
                    lenses.respond(
                        store, int(path[1]), form.get("action", ""), form.get("note") or None
                    )
                elif path == ["tenet"]:
                    tenets.add(store, form.get("body", "").strip(), form.get("scope") or None)
                elif len(path) == 3 and path[0] == "tenet" and path[1].isdigit():
                    act = {"approve": tenets.approve, "reject": tenets.reject}
                    act["revert"] = tenets.revert
                    if path[2] not in act:
                        raise ValueError(f"unknown tenet action {path[2]!r}")
                    act[path[2]](store, int(path[1]))
                elif path == ["dcf", "assumptions"]:
                    lines = shared_post(store, form)
                    if lines is not None:
                        page = shared_page(store, lines)
                        self._send(HTTPStatus.OK, page.encode(), "text/html; charset=utf-8")
                        return
                    back = "/dcf/assumptions"
                elif len(path) == 3 and path[0] == "dcf":
                    page = self._dcf_tool(store, path[1].upper(), path[2], form, files)
                    if page is not None:
                        self._send(HTTPStatus.OK, page.encode(), "text/html; charset=utf-8")
                        return
                    back = f"/c/{quote(path[1].upper())}"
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
                    done = (dcf.edit if base else dcf.new)(
                        store,
                        path[1].upper(),
                        changes,
                        on=dt.date.today().isoformat(),
                        preview=preview,
                    )
                    if preview and isinstance(done, dict):
                        page = _page(
                            "DCF preview",
                            _mast(f"{path[1].upper()} DCF", "Preview")
                            + dcf_panel(store, path[1].upper(), done),
                        )
                        self._send(HTTPStatus.OK, page.encode(), "text/html; charset=utf-8")
                        return
                    store.commit()
                    back = f"/c/{quote(path[1].upper())}"
                elif len(path) == 2 and path[0] == "j" and path[1].isdigit():
                    journal.act(
                        store, int(path[1]), form.get("action", ""), form.get("value") or None
                    )
                else:
                    self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")
                    return
            except ValueError as refused:
                if store.in_transaction:
                    store.rollback()
                page = _page(
                    "Refused",
                    _mast("Not done", "Refused")
                    + f"<p>{escape(str(refused))}</p><p><a href='{escape(back)}'>Back</a></p>",
                )
                self._send(HTTPStatus.BAD_REQUEST, page.encode(), "text/html; charset=utf-8")
                return
            finally:
                store.close()
            self._send(HTTPStatus.SEE_OTHER, b"", "text/plain", {"Location": back})

        def _dcf_tool(
            self,
            store: KernelStore,
            ticker: str,
            verb: str,
            form: dict[str, str],
            files: dict[str, tuple[str, bytes]],
        ) -> str | None:
            """One workbook action; a page to show (rebuild preview, the assumption pass) or
            None to go back to the company page."""
            day = dt.date.today().isoformat()
            if verb == "import":
                if "workbook" not in files or not files["workbook"][1]:
                    raise ValueError("choose the edited workbook first")
                import_workbook(store, ticker, *files["workbook"])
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
            elif verb == "pull":
                if kit.pull is None:
                    raise ValueError("Google Sheets is not wired in this reader")
                kit.pull(store, ticker)
                store.commit()
            elif verb == "rebuild":
                saving = form.get("action") == "save"
                done = dcf.rebuild(store, ticker, on=day, preview=not saving)
                if isinstance(done, dict):
                    return rebuild_page(ticker, done)
                store.commit()
            elif verb == "assume" and form.get("action") == "save":
                loaded: object = json.loads(form.get("proposal") or "{}")
                if not isinstance(loaded, dict):
                    raise ValueError("the reviewed proposal is missing")
                dcf_assume.save(store, ticker, cast(dict[str, Any], loaded), on=day)
                store.commit()
            elif verb == "assume":
                if kit.assume is None:
                    raise ValueError("the assumption pass needs the LLM writer (kernel serve)")
                proposal = kit.assume(store, ticker)
                return assume_page(store, ticker, proposal)
            else:
                raise ValueError(f"unknown DCF action {verb!r}")
            return None

    return Handler


def serve(
    db: Path, *, root: Path, since: str, port: int = PORT, tools: Tools | None = None
) -> None:
    """Serve on loopback only until interrupted."""
    KernelStore.open(db).close()  # refuse early on a wrong schema version
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(db, root, since, port, tools))
    print(f"kernel reader on http://127.0.0.1:{port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
