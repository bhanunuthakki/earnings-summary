"""``kernel serve``: the owner's read-only reader over a kernel database (loopback only).

Today lists each portfolio issuer with its case and what changed; Company shows the readout
with every cite linked, the code verdicts and the journal; ``/s/<f|p|d><id>`` is the one
source panel; ``/b/<sha>`` serves stored bytes. The only writes are journal actions (POST,
same origin). Ask runs from the CLI (``kernel ask``); its history is listed here.
"""

from __future__ import annotations

import datetime as dt
import json
import mimetypes
import os
import re
import sqlite3
from collections.abc import Callable, Iterable, Sequence
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, quote, urlsplit

from kernel import (
    commitments,
    dcf,
    etf,
    factors,
    facts,
    insiders,
    journal,
    loop,
    portfolio,
    prebrief,
    review,
    risk,
    roster,
    thesis,
    valuation,
)
from kernel.store import KernelStore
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
@media (max-width: 720px) {
  .rv-row { grid-template-columns: auto minmax(0, 1fr); }
  .rv-pick { grid-column: 2; }
}
@media (max-width: 720px) {
  main { padding: var(--sp-3); }
  form.add { grid-template-columns: 1fr 1fr; }
  form.add textarea, form.add button { grid-column: 1 / -1; }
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


def markdown(body: str) -> str:
    """The readout's Markdown subset: ``##`` headings, ``-`` bullets, paragraphs, bold."""
    html: list[str] = []
    in_list = False
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("- ") and not in_list:
            html.append("<ul>")
            in_list = True
        elif not stripped.startswith("- ") and in_list:
            html.append("</ul>")
            in_list = False
        if not stripped:
            continue
        if stripped.startswith("#"):
            level = min(len(stripped) - len(stripped.lstrip("#")) + 1, 4)
            html.append(f"<h{level}>{_cites(stripped.lstrip('# '))}</h{level}>")
        elif stripped.startswith("- "):
            html.append(f"<li>{_cites(stripped[2:])}</li>")
        else:
            html.append(f"<p>{_cites(stripped)}</p>")
    if in_list:
        html.append("</ul>")
    return "".join(html)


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


def split_adjusted(row: sqlite3.Row) -> bool:
    """A share count or per-share value moved by a whole-number ratio: a stock split
    restates the history, not the business."""
    old, new = row["old_value"], row["value"]
    if not old or not new or not re.search(r"share|eps", str(row["metric_key"])):
        return False
    ratio = max(abs(old / new), abs(new / old))
    return ratio >= 2 and abs(ratio - round(ratio)) <= 0.02 * round(ratio)


def _alerts(rows: Sequence[sqlite3.Row], back: str) -> str:
    """Open disclosure changes (``sweep.run``), each with its source and a dismiss button."""
    if not rows:
        return _empty("No open disclosure change.")
    return _table(
        ["Ticker", "Change", "What", ""],
        [
            f"<tr><td class='mono'>{escape(str(r['ticker'] or ''))}</td>"
            f"<td>{escape(str(r['kind']).split(':', 1)[-1].replace('_', ' '))}</td>"
            f"<td class='wrap'>{_cites(str(r['body']))}</td><td><form method='post' action='/alert/{r['id']}/dismiss'>"
            f"<input type='hidden' name='next' value='{escape(back)}'>"
            "<button class='k-btn k-btn-quiet k-btn-sm'>dismiss</button></form></td></tr>"
            for r in rows
        ],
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
    restated = [r for r in store.restatements(limit=200) if not split_adjusted(r)][:50]
    restated_html = (
        _table(
            ["Ticker", "Metric", "Period", "Filed", "Was", "Now"],
            [
                f"<tr><td class='mono'>{escape(r['ticker'])}</td><td>{escape(r['metric_key'])}</td>"
                f"<td class='num'>{escape(str(r['period_type'] or ''))} {escape(str(r['period_end']))}</td>"
                f"<td class='num'>{escape(str(r['filed'] or '-'))}</td>"
                f"<td class='num'><a href='/s/f{r['old_id']}'>{_number(r['old_value'], r['unit'])}</a></td>"
                f"<td class='num'><a href='/s/f{r['id']}'>{_number(r['value'], r['unit'])}</a></td></tr>"
                for r in restated
            ],
        )
        if restated
        else _empty("No restated fact.")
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
        + _section("Coming prints", _coming(store, root))
        + _section("Readouts due", due_html)
        + _section("Restatements", restated_html)
        + _section("Disclosure changes", _alerts(store.alerts(limit=30), "/"))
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
            f"<div class='prose'>{markdown(str(readout['body_md']))}</div>"
        )
    else:
        body += _empty("No readout yet.")
    body += _section(
        f"Thesis rules · {periods[0] if periods else 'no check'}",
        _table(["Rule", "Verdict", "Quarters"], _rule_rows(checks, owner))
        if checks
        else _empty("No code verdicts yet."),
    )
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
    body += _section(
        "Disclosure changes", _alerts(store.alerts(issuer_id=issuer_id, limit=20), here)
    )
    body += _section("Valuation", _stored_valuation(store, issuer_id))
    body += _section("DCF", dcf_panel(store, ticker))
    body += _section("Journal", _journal_list(store.journal(issuer_id=issuer_id), here))
    body += _section("Ask", _ask_form(ticker))
    body += _section("Add to the journal", _journal_form(ticker, here))
    return _page(ticker.upper(), body)


def artifact_page(store: KernelStore, artifact_id: int) -> str:
    row = store.artifact_by_id(artifact_id)
    if row is None:
        raise NotFoundError(str(artifact_id))
    title = f"{row['ticker'] or ''} {row['kind']} {str(row['period_end'])[:10]}"
    return _page(
        title,
        _mast(title, str(row["verification"]))
        + f"<div class='prose'>{markdown(str(row['body_md']))}</div>",
    )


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
        f"<dt>Source</dt><dd><a href='{escape(str(doc['url'] or ''))}' rel='noreferrer'>"
        f"{escape(str(doc['url'] or '—'))}</a></dd></dl><p>{link}</p>"
    )


def _locator(locator: dict[str, Any]) -> str:
    return " ".join(
        f"{key} {value}" for key, value in locator.items() if key not in {"current", "extractor"}
    )


def _passage_block(passage: sqlite3.Row, highlight: dict[str, Any] | None = None) -> str:
    locator = json.loads(passage["locator_json"] or "{}")
    if passage["cells_json"]:
        cells = json.loads(passage["cells_json"])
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
        (f for f in resolved.facts if ident in {f.fact_id, *(a.fact_id for a in f.alternates)}),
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
            f"{' · alternates ' + alternates if alternates else ''}</dd>"
        )
    inputs = json.loads(fact["inputs_json"] or "{}")
    formula = ""
    if inputs:
        formula = (
            f"<dt>Formula</dt><dd class='mono'>{escape(str(inputs.get('display') or fact['formula_id']))}</dd>"
            + "".join(
                f"<dt>{escape(str(i.get('role')))}</dt><dd><a href='/s/f{i['fact_id']}'>f{i['fact_id']}</a> "
                f"{escape(str(i.get('metric_key')))} {escape(str(i.get('period_end')))} "
                f"<span class='mono'>{_number(i.get('value'), None)}</span></dd>"
                for i in inputs.get("inputs", [])
                if i.get("fact_id")
            )
        )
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


_DECISION_FIELDS = (
    ("recommendation_kind", ""),
    ("recommendation_value", ""),
    ("conviction", "conviction "),
    ("user_action_kind", ""),
    ("outcome_label", "outcome "),
    ("outcome_pct", "outcome % "),
    ("falsifier", "falsifier: "),
)


def _decision(row: sqlite3.Row) -> str:
    """A decision's structured fields; legacy kept the call there, not in the note."""
    if row["kind"] != "decision" or not row["detail_json"]:
        return ""
    detail = json.loads(str(row["detail_json"]))
    parts = [
        f"{label}{f'{v:.3g}' if isinstance(v := detail[k], float) else v}"
        for k, label in _DECISION_FIELDS
        if detail.get(k) not in (None, "")
    ]
    return f"<br><small>{escape(' · '.join(parts))}</small>" if parts else ""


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
            f"<tr><td>{ticker}</td><td><span class='k-chip'>{escape(str(row['kind']))}</span></td>"
            f"<td>{escape(str(row['body']))}{_decision(row)}<br><small class='k-label'>{escape(str(row['author']))} · "
            f"{escape(str(row['created_at'])[:10])} · {escape(str(row['status']))}</small></td>"
            f"<td class='hide-narrow'>{actions}</td></tr>"
        )
    return _table(["Ticker", "Kind", "Entry", ""], out)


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
        + _section("Add", _journal_form(None, "/j"))
        + _journal_list(rows, "/j"),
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
    return (
        f"<div class='prose'>{markdown(head)}</div>"
        + _table(["Scenario", "Per share"], values)
        + (f"<p class='k-label'>Expected value weights: {escape(weighted)}</p>" if weighted else "")
        + implied
        + shown
        + editor
    )


PORTFOLIO_SCOPE = "PORTFOLIO"  # ask.PORTFOLIO; the reader does not import ask


def _weight(row: sqlite3.Row) -> str:
    return f"{float(row['value']) * 100:.1f}% [s:{row['id']}]"


def portfolio_page(store: KernelStore) -> str:
    """Weights, zones and posture as ratios (never market values), the chip and the cash band."""
    day = dt.date.today()
    held = portfolio.book(store, day.isoformat())
    rows = [
        f"<tr><td><a class='mono' href='/c/{quote(t)}'>{escape(t)}</a></td>"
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
            f"<a class='mono' href='/c/{quote(r['ticker'])}'>{escape(r['ticker'])}</a>",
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
        "vs intent reads an open journal sizing intent with target_weight_pct; a dash means "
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
    body = [
        f"<tr><td><a class='mono' href='/c/{quote(r['ticker'])}'>{escape(r['ticker'])}</a></td>"
        f"<td>{escape(str(r['note'] or ''))}</td><td class='num'>{escape(str(r['added_at'] or '')[:10])}</td>"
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
    return (
        _table(["Ticker", "Note", "Added", ""], body) if body else _empty("The list is empty.")
    ) + add


def _journal_form(ticker: str | None, back: str) -> str:
    kinds = "".join(f"<option>{k}</option>" for k in journal.KINDS)
    return (
        "<form class='add' method='post' action='/j'>"
        f"<input name='ticker' placeholder='Ticker' value='{escape(ticker or '')}' aria-label='Ticker'>"
        f"<select name='kind' aria-label='Kind'>{kinds}</select>"
        "<textarea name='body' required placeholder='Note, question or decision' aria-label='Entry'></textarea>"
        f"<input type='hidden' name='next' value='{escape(back)}'>"
        "<button class='k-btn k-btn-primary'>Add</button></form>"
    )


# Answers one question and returns its conversation id; __main__ wires the LLM writer.
Asker = Callable[[KernelStore, str, str], int | None]


def _ask_form(ticker: str | None) -> str:
    return (
        "<form class='add' method='post' action='/a'>"
        f"<input name='ticker' placeholder='Ticker' value='{escape(ticker or '')}' required aria-label='Ticker'>"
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
    body = "".join(
        f"<div class='k-well'><p class='k-label'>{escape(str(m['role']))}</p>"
        f"<div class='prose'>{markdown(str(m['body']))}</div></div>"
        for m in messages
    )
    return _page("Ask", _mast(f"Conversation {conversation_id}", "Ask") + body)


# --- review: keep or discard legacy data before cutover (review.py) -------------------------

# Saves a mark without a page load and keeps the counts current. Without it the form posts.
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


def make_handler(
    db: Path, root: Path, since: str, port: int, asker: Asker | None = None
) -> type[BaseHTTPRequestHandler]:
    origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}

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
            else:
                self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")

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
            length = min(int(self.headers.get("Content-Length") or 0), 64_000)
            form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}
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
                    if asker is None:
                        raise ValueError("Ask is not available: the reader runs without a writer")
                    question = form.get("question", "").strip()
                    if not question:
                        raise ValueError("empty question")
                    cid = asker(store, form.get("ticker", "").strip().upper(), question)
                    back = f"/a/{cid}" if cid is not None else "/a"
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
                self._send(
                    HTTPStatus.BAD_REQUEST, str(refused).encode(), "text/plain; charset=utf-8"
                )
                return
            finally:
                store.close()
            self._send(HTTPStatus.SEE_OTHER, b"", "text/plain", {"Location": back})

    return Handler


def serve(
    db: Path, *, root: Path, since: str, port: int = PORT, asker: Asker | None = None
) -> None:
    """Serve on loopback only until interrupted."""
    KernelStore.open(db).close()  # refuse early on a wrong schema version
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(db, root, since, port, asker))
    print(f"kernel reader on http://127.0.0.1:{port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
