"""Option B v4 pages: the report layout with its reading spine, Explorer, Library and Trust.

Each page function returns HTML for ``reader._page``. Nothing here writes. Every read is a
``KernelStore`` method, and every figure shown comes from ``facts.get``, the one resolver.
"""

from __future__ import annotations

import datetime as dt
import functools
import json
import re
import sqlite3
import time
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from typing import Any, NamedTuple, cast
from urllib.parse import quote, urlencode

from kernel import (
    acquire,
    calc,
    commitments,
    dcf,
    dcf_sheets,
    extract,
    facts,
    guards,
    ir_docs,
    issuers,
    loop,
    modeleval,
    ownerbar,
    prebrief,
    research,
    review,
    segments,
    sweep,
    thesis,
)
from kernel.reader_style import SOURCE_TAGS, drawer, source_tag
from kernel.store import KernelStore

GROUPS = ("Portfolio", "Evaluation", "Watchlist")
_KINDS = {
    research.KIND: "Research brief",
    loop.KIND: "Post-earnings readout",
    prebrief.KIND: "Pre-earnings brief",
    "exec_pay": "Executive pay review",
    "red_team": "Red-team review",
}
_DOCUMENTS = {
    acquire.EARNINGS_KIND: "Earnings release",
    acquire.OTHER_FILING_KIND: "SEC filing",
    acquire.PROXY_KIND: "Proxy statement",
    "sec_annual_report": "Annual report",
    "sec_quarterly_report": "Quarterly report",
    "ir_press_release": "Press release",
    "ir_presentation": "Slide deck",
    "ir_transcript": "Earnings call",
    "earnings_call_transcript": "Earnings call",
}
_CURRENCY = re.compile(r"[A-Z]{3}")
_PERCENT = {"percent", "pct", "%"}


def number(value: float | None, unit: str | None) -> str:
    if value is None:
        return "—"
    if unit in _PERCENT:
        return f"{value:,.2f}%"
    if abs(value) >= 1e9:
        return f"{value / 1e9:,.2f}B"
    if abs(value) >= 1e6:
        return f"{value / 1e6:,.1f}M"
    return f"{value:,.4g}"


def _measure(unit: str | None, currency: str | None = None) -> str:
    """What to print after a number: its currency code, ``bps`` or ``pp``. A percentage has its
    sign already, and a count has nothing."""
    if unit in _PERCENT:
        return ""
    named = currency or unit or ""
    return f" {named}" if _CURRENCY.fullmatch(named) or named in {"bps", "pp"} else ""


def day(text: object) -> str:
    """``2026-09-30`` (or a stamp that starts so) as ``Sep 30, 2026``; other text as it is."""
    try:
        found = dt.date.fromisoformat(str(text or "")[:10])
    except ValueError:
        return str(text or "")
    return f"{found:%b} {found.day}, {found.year}"


def _moment(stamp: object) -> str:
    text = str(stamp or "")
    return f"{day(text)}, {text[11:16]} UTC" if len(text) >= 16 else day(text)


def kind_name(kind: object) -> str:
    text = str(kind)
    return _KINDS.get(text) or text.replace("_", " ").capitalize()


def _many(count: int, one: str, more: str | None = None) -> str:
    return f"{count:,} {one if count == 1 else more or one + 's'}"


def _names(tickers: Iterable[str], cap: int = 6) -> str:
    found = sorted(set(tickers))
    rest = len(found) - cap
    return ", ".join(found[:cap]) + (f" and {rest} more" if rest > 0 else "")


def _head(label: str, *, num: bool = False, sort: bool = False) -> str:
    cls = " class='num'" if num else ""
    if not sort:
        return f"<th{cls}>{escape(label)}</th>"
    return (
        f"<th{cls} aria-sort='none'><button type='button' class='th'>{escape(label)}</button></th>"
    )


def _grid(heads: Sequence[str], rows: Sequence[str], *, sort: bool = False) -> str:
    return (
        f"<div class='box'><table class='tbl'{' data-sort' if sort else ''}><thead><tr>"
        f"{''.join(heads)}</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
    )


def _title(title: str, lede: str, aside: str = "") -> str:
    return (
        f"<div class='head-row'><div class='k-doc-mast'><h1 class='k-section-title'>{escape(title)}"
        f"</h1><p class='lede'>{escape(lede)}</p></div>{aside}</div>"
    )


def _sub_head(title: str, note: str = "") -> str:
    return f"<div class='sec-head'><h2>{escape(title)}</h2><span class='sub'>{escape(note)}</span></div>"


def _copy(text: str, label: str) -> str:
    return (
        "<button type='button' class='k-btn k-btn-quiet k-btn-sm' "
        f"data-copy='{escape(text)}'>{escape(label)}</button>"
    )


# --- tracked companies -----------------------------------------------------------------------


class Company(NamedTuple):
    issuer_id: int
    ticker: str
    name: str  # empty when no source has given one
    group: str
    note: str

    @property
    def title(self) -> str:
        return f"{self.ticker} ({self.name})" if self.name else self.ticker


@functools.lru_cache(maxsize=512)
def _thesis_at(ticker: str, root: Path, _stamp: tuple[int, int]) -> thesis.Thesis | None:
    return thesis.get(ticker, root)


def _thesis_path(ticker: str, root: Path) -> Path:
    return root / f"{issuers.thesis_file(ticker)}.json"


def owner_thesis(ticker: str, root: Path) -> thesis.Thesis | None:
    """The owner's thesis file, read again only when it changes. None when there is none or it
    cannot be read: every page names companies, so one bad file must not stop them. Trust lists
    a file that cannot be read."""
    try:
        at = _thesis_path(ticker, root).stat()
        return _thesis_at(ticker, root, (at.st_mtime_ns, at.st_size))
    except (OSError, TypeError, ValueError):
        return None


def tracked(store: KernelStore, root: Path = thesis.DEFAULT_ROOT) -> list[Company]:
    """Every name on the owner's three lists, once: holdings, then evaluation, then watchlist.
    The name is the one in the owner's thesis file, else the stored one (SEC, Portfolio Tracker
    or a market quote); a company with neither shows its ticker."""
    noted: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for group in GROUPS[1:]:
        for row in store.owner_list(group.lower()):
            noted[str(row["ticker"])].append((group, str(row["note"] or "").strip()))
    held, stored_names = store.portfolio_tickers(), store.issuer_names()
    out: list[Company] = []
    for ticker in [*held, *(t for t in noted if t not in held)]:
        issuer_id = store.issuer_id(ticker)
        assert issuer_id is not None
        owner = owner_thesis(ticker, root)
        name = str(owner.document.get("name") or "").strip() if owner else ""
        name = name or stored_names.get(issuer_id, "")
        notes = dict.fromkeys(note for _, note in noted[ticker] if note)
        group = "Portfolio" if ticker in held else noted[ticker][0][0]
        out.append(Company(issuer_id, ticker, name, group, " · ".join(notes)))
    return sorted(out, key=lambda c: (GROUPS.index(c.group), c.ticker))


def jump(store: KernelStore, root: Path) -> str:
    """The topbar's company picker (the kit makes it searchable; any letter key opens it)."""
    options = "".join(
        f"<option value='{escape(c.ticker)}' data-search-aliases='{escape(c.group)}'>"
        f"{escape(c.ticker + (' · ' + c.name if c.name else ''))}</option>"
        for c in tracked(store, root)
    )
    return (
        "<select class='jump' data-k-select-default='true' aria-label='Company'>"
        f"<option value=''>Go to a company</option>{options}</select>"
    )


# --- report ----------------------------------------------------------------------------------


class Heading(NamedTuple):
    level: int  # 2 or 3
    slug: str
    text: str


def heading(level: int, words: str, outline: Sequence[Heading]) -> Heading:
    """A heading with its plain text and an id that is the same on every render."""
    text = re.sub(r"\s*\[[fptsd]:[^\]]+\]|\*\*", "", words).strip()
    base = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "section"
    taken, slug, copy = {h.slug for h in outline}, base, 2
    while slug in taken:
        slug, copy = f"{base}-{copy}", copy + 1
    return Heading(level, slug, text)


def _nested(outline: Sequence[Heading]) -> list[tuple[Heading, list[Heading]]]:
    """Each section with its sub-sections; a sub-heading above any section stands alone."""
    out: list[tuple[Heading, list[Heading]]] = []
    for item in outline:
        if item.level == 3 and out and out[-1][0].level == 2:
            out[-1][1].append(item)
        else:
            out.append((item, []))
    return out


class Audit(NamedTuple):
    label: str
    value: str
    flagged: bool = False
    page: str = ""  # the reader page that shows it, without its leading slash


def _basis(store: KernelStore, issuer_id: int) -> str:
    """The accounting basis the filings state for the income statement."""
    lines = store.admitted_facts(issuer_id, ["fin:revenue", "fin:net_income"])
    stated = {str(f["basis"] or "").upper() for f in lines if f["kind"] == "reported"}
    return " + ".join(sorted(stated & {"GAAP", "IFRS"})) or "Not stated"


def edition(store: KernelStore, row: sqlite3.Row) -> list[Audit]:
    """What a reader checks before trusting this edition. Every count is a query that ran; a
    report tied to no issuer says ``Not checked``, never 0."""
    out = [Audit("Verification", str(row["verification"]))]
    if row["issuer_id"] is None or not row["ticker"]:
        return [*out, Audit("Segment breaks", "Not checked"), Audit("Basis", "Not checked")]
    issuer_id, ticker = int(row["issuer_id"]), str(row["ticker"])
    breaks = segments.active_breaks(store, ticker)
    for kind, label in ((segments.BREAK, "Segment breaks"), (segments.BASIS_BREAK, "Basis breaks")):
        ends = sorted(str(b["period_end"])[:10] for b in breaks if b["type"] == kind)
        if ends:
            latest = dt.date.fromisoformat(ends[-1])
            where = f"c/{quote(ticker)}#segment-history"
            out.append(Audit(label, f"{len(ends)} · {latest:%b %Y}", True, where))
        elif kind == segments.BREAK:
            out.append(Audit(label, "0"))
    red_team = sum(
        r["kind"] == "question" and json.loads(r["detail_json"] or "{}").get("source") == "red_team"
        for r in store.journal(issuer_id=issuer_id, status="open")
    )
    if red_team:
        out.append(Audit("Red-team open", str(red_team), True, "triage"))
    agent_q = sum(
        q["answer"] is None and str(q.get("link") or "").upper() == f"/C/{ticker}"
        for q in review.questions(store)
    )
    if agent_q:
        out.append(Audit("Open questions", str(agent_q), True, "review"))
    return [*out, Audit("Basis", _basis(store, issuer_id))]


def report(
    *, kicker: str, title: str, prose: str, outline: Sequence[Heading], audit: Sequence[Audit]
) -> str:
    """The report layout: a reading spine (a numbered rail while the side panel is open), and
    one column. The edition audit sits at the foot of the spine."""
    sections = _nested(outline)
    items = "".join(
        f"<a class='spine-item' href='#{top.slug}'><span class='n'>{n:02d}</span>"
        f"<span>{escape(top.text)}</span></a>"
        + (
            "<div class='spine-sub'>"
            + "".join(f"<a href='#{s.slug}'>{escape(s.text)}</a>" for s in subs)
            + "</div>"
            if subs
            else ""
        )
        for n, (top, subs) in enumerate(sections, 1)
    )
    ticks = "".join(
        f"<a class='rail-tick' href='#{top.slug}' title='{escape(top.text)}' "
        f"aria-label='{escape(top.text)}'>{n:02d}</a>"
        for n, (top, _) in enumerate(sections, 1)
    )
    checks = "".join(
        f"<div class='audit-row'><dt>{escape(a.label)}</dt><dd{' class=flag' if a.flagged else ''}>"
        + (f"<a href='/{escape(a.page)}'>{escape(a.value)}</a>" if a.page else escape(a.value))
        + "</dd></div>"
        for a in audit
    )
    flags = [f"{a.label}: {a.value}" for a in audit if a.flagged]
    pip = (
        f"<span class='audit-pip' title='{escape('; '.join(flags))}'>!{len(flags)}</span>"
        if flags
        else ""
    )
    return (
        "<div class='report-shell'><aside class='spine' aria-label='Reading spine'>"
        "<div class='spine-stick'><nav class='spine-nav' aria-label='Sections'>"
        f"<div class='spine-label'>In this report</div>{items}</nav>"
        "<div class='spine-audit'><div class='spine-label'>Edition Audit</div>"
        f"<dl>{checks}</dl></div></div></aside>"
        "<aside class='spine-rail' aria-label='Section numbers'><div class='spine-stick'><nav>"
        "<button type='button' class='rail-expand' aria-label='Close the panel and widen the spine'>"
        f"&rsaquo;&rsaquo;</button>{ticks}</nav>{pip}</div></aside>"
        f"<main class='report-main'><div class='kicker'>{escape(kicker)}</div>"
        f"<h1 class='rep-h1'>{escape(title)}</h1><div class='prose'>{prose}</div>"
        "<div class='end-mark'></div></main></div>"
    )


# --- Explorer --------------------------------------------------------------------------------

_CALLS = extract.TRANSCRIPT_KINDS
_CORE = {
    acquire.EARNINGS_KIND,
    ir_docs.RELEASE_KIND,
    ir_docs.PRESENTATION_KIND,
    *extract.REPORT_KINDS,
}
_LEGACY = "legacy:"  # marks the kind of a document carried over from the first system
_READ_KINDS = sorted(mark + kind for kind in {*_CORE, *_CALLS} for mark in ("", _LEGACY))
_BREAKS = (segments.BREAK, segments.BASIS_BREAK)
_ACRONYMS = re.compile(r"\b(eps|sbc|fcf|roe|roic|ebitda|arr|nrr|rpo|aws|r&d|sg&a|ttm|yoy)\b", re.I)
METRIC_HITS, PASSAGE_HITS, COMPANY_HITS = 12, 8, 2
SCAN_DOCUMENTS = 3  # the newest of each company, read in full


class Metric(NamedTuple):
    key: str
    label: str
    letter: str  # a ``SOURCE_TAGS`` key
    periods: int


@dataclass
class Holdings:
    """What the kernel holds on one company."""

    metrics: list[Metric] = field(default_factory=list[Metric])
    segments: list[str] = field(default_factory=list[str])
    quarters: int = 0
    calls: int = 0
    documents: int = 0

    def count(self, letter: str) -> int:
        return len({m.key for m in self.metrics if m.letter == letter})

    def kpis(self) -> list[tuple[str, str]]:
        """(source letter, label) of the company's own KPIs and segments, then guidance."""
        own = [("K", m.label) for m in self.metrics if m.letter == "K" and not _segment(m.key)]
        named = [("K", f"{name} revenue") for name in self.segments]
        guided = [("M", f"{m.label} guidance") for m in self.metrics if m.letter == "M"]
        return list(dict.fromkeys([*own, *named, *guided]))


def _segment(key: str) -> bool:
    return key.startswith("segment:")


def _letter(kind: str, key: str, own: Collection[str]) -> str:
    """Where a figure comes from. Guidance is a claim about a coming period, kept under its own
    key (``commitments.CLAIM``). A ``management_claim`` on any other key is a KPI management gave
    as a bound for a quarter that ended (``call_kpis``: "over 121%"), so it is no guidance."""
    if key.startswith(commitments.CLAIM):
        return "M"
    if kind == "consensus":
        return "T"
    if kind == "management_claim" or key in own or _segment(key):
        return "K"
    return "D" if kind == "derived" else "R"


_TOKEN = re.compile(r"[a-z]\w*(?:@\d+)?:\S")  # a stored key inside a label
_FORMULAS = {  # a formula over other metrics: what parts them in its key, and its name
    "yoy": ("", "{} growth"),
    "yoy_pp": ("", "change in {} from a year earlier"),
    "change_bps": ("", "change in {} from a year earlier"),
    "sum_change_pp": ("", "change in {} from a year earlier"),
    "decel": ("", "slowdown in {} growth"),
    "yoy_decel_bps": ("", "slowdown in {} growth"),
    "delta": ("", "change in {} from the quarter before"),
    "trend_low": ("", "lowest projected {}"),
    "trend_high": ("", "highest projected {}"),
    "ratio": ("/", "{} as a share of {}"),
    "ttm_ratio": ("/", "{} as a share of {}, last four quarters"),
    "ttm_ratio_mixed": ("/", "{} as a share of {}, last four quarters"),
    "difference": (",", "{} less {}"),
    "ex_items": ("", "{} excluding one-time items"),
}


def _capital(text: str) -> str:
    """A name with a capital first letter; ``cRPO`` stays as it is written."""
    return text if text[1:2].isupper() else text[:1].upper() + text[1:]


def _inside(text: str) -> str:
    """A name within another: ``Paid seats`` as ``paid seats``, but ``AWS sales`` as it is."""
    return text[:1].lower() + text[1:] if text[1:2].islower() else text


def metric_name(key: str, label: str | None = None, names: Mapping[str, str] | None = None) -> str:
    """A metric in plain words: its label, or words built from its key when the label is itself
    a stored key (a formula's and a guidance claim's are). ``names`` is ``metric_names``."""
    key, names = key.removeprefix(commitments.CLAIM), names or {}
    if key in names:
        return names[key]
    if label is None or _TOKEN.search(label):
        family, _, rest = key.removeprefix("calc:").partition(":")
        mark, shape = _FORMULAS.get(family.partition("@")[0], ("", ""))
        if rest and shape:
            if family.startswith("trend_"):
                rest = rest.split(":", 2)[-1]  # after its two window lengths
            parts = rest.split(mark, 1) if mark else rest.split("+")
            named = [_inside(metric_name(part, None, names)) for part in parts]
            if not mark:
                named = [" + ".join(named)]
            elif len(named) != 2:
                shape = "{}"
            return _capital(shape.format(*named))
        base, dims = calc.member(key)
        if dims != "{}":
            member = " · ".join(map(str, cast(dict[str, object], json.loads(dims)).values()))
            return f"{member} {_inside(metric_name(base.rpartition(':')[2]))}"
        label = ("segment " if _segment(key) else "") + key.rpartition(":")[2]
    return _capital(_ACRONYMS.sub(lambda m: m[0].upper(), label.replace("_", " ").strip()))


def metric_names(store: KernelStore, issuer_id: int) -> dict[str, str]:
    """The issuer's own metrics (its KPIs) in plain words, by key."""
    own = store.metric_labels(issuer_id, "")
    plain = {key: metric_name(key, label) for key, label in own if not _TOKEN.search(label)}
    return {key: metric_name(key, label, plain) for key, label in own}


def _revenue_quarters(store: KernelStore, company: Company) -> int:
    """How many quarters (or the issuer's own shortest periods) of revenue are on file."""
    ends = {
        facts.iso_date(f["period_end"])
        for f in store.admitted_facts(company.issuer_id, ["fin:revenue"])
        if f["kind"] in {"reported", "derived"}
        and f["value"] is not None
        and issuers.single_period(company.ticker, f["period_type"], "fin:revenue")
    }
    return len(facts.quarters(end for end in ends if end))


_Stamp = tuple[object, ...]
_HELD: dict[tuple[Path, int], tuple[_Stamp, Holdings]] = {}
HELD_SECONDS = 600  # the longest a kept count stands, whatever the file's clock says


def _stamp(store: KernelStore) -> _Stamp:
    """A value that changes when any process writes the database: the size and time of the file
    and of its write-ahead log (an empty log is made again on each open, so it says nothing)."""
    out: list[object] = [int(time.monotonic() // HELD_SECONDS)]
    for path in (store.path, store.path.with_name(store.path.name + "-wal")):
        if path.exists() and (at := path.stat()).st_size:
            out.append((path.name, at.st_mtime_ns, at.st_size))
    return tuple(out)


def on_file(store: KernelStore, company: Company) -> Holdings:
    """What is held on ``company``, counted once per state of the database: the count reads every
    fact of the company, and Explorer shows it for every company on every view and search."""
    if store.in_transaction:  # rows not yet committed do not move the file's stamp
        return _count(store, company)
    slot, now = (store.path.resolve(), company.issuer_id), _stamp(store)
    kept = _HELD.get(slot)
    if kept is None or kept[0] != now:
        kept = _HELD[slot] = (now, _count(store, company))
    return kept[1]


def _count(store: KernelStore, company: Company) -> Holdings:
    keys = [k for k in store.issuer_metric_keys(company.issuer_id) if k not in _BREAKS]
    names = metric_names(store, company.issuer_id)
    periods: dict[tuple[str, str], set[str]] = defaultdict(set)
    labels: dict[str, str] = {}
    members: dict[str, set[str]] = defaultdict(set)
    for fact in store.admitted_facts(company.issuer_id, keys):
        key, kind, end = (
            str(fact["metric_key"]),
            str(fact["kind"]),
            facts.iso_date(fact["period_end"]),
        )
        if end is None:
            continue
        about = key.removeprefix(commitments.CLAIM)
        if about not in labels:
            labels[about] = metric_name(key, fact["metric_label"], names)
        periods[(about, _letter(kind, key, names))].add(end)
        if kind not in {"reported", "derived"} or fact["value"] is None:
            continue
        if key == segments.REVENUE:
            dims = cast(dict[str, object], json.loads(fact["dims_json"] or "{}"))
            if set(dims) == {"segment"}:
                members[end].add(str(dims["segment"]))
    out = Holdings(
        metrics=sorted(
            (
                Metric(key, labels[key], letter, len(ends))
                for (key, letter), ends in periods.items()
            ),
            key=lambda m: (-m.periods, m.label),
        ),
        segments=sorted(members[max(members)]) if members else [],
        quarters=_revenue_quarters(store, company),
    )
    calls: set[str] = set()
    for row in store.documents(issuer_id=company.issuer_id):
        kind, end = str(row["kind"]).removeprefix(_LEGACY), facts.iso_date(row["period_end"])
        if kind in _CALLS and end:
            calls.add(end)
        out.documents += kind in _CORE
    out.calls = len(facts.quarters(calls))
    return out


def _chat_prompt(company: Company, held: Holdings) -> str:
    kpis = ", ".join(label for _, label in held.kpis()[:20]) or "none on file"
    return (
        f"Use Counterread's stored evidence on {company.title}. On file: "
        f"{_many(held.quarters, 'quarter')} of revenue, {held.count('R')} reported and "
        f"{held.count('D')} derived financial metrics, {_many(held.calls, 'call transcript')} and "
        f"{_many(held.documents, 'core document')}. Company KPIs and segments: {kpis}. Give the "
        "period and source of every figure, and say plainly when a figure is not on file."
    )


def _thesis_prompt(company: Company, held: Holdings) -> str:
    return (
        f"Build a first thesis on {company.title}, a name on my watchlist. My note: "
        f"{company.note or 'none yet'}. Counterread holds {_many(held.quarters, 'quarter')} for it, "
        "so work from primary filings and label every third-party figure. Cover how it makes money, "
        "what must be true at today's price, the three risks that would break it, and the KPIs to "
        "track. Say plainly what you cannot support."
    )


def _company_cell(company: Company) -> str:
    return (
        f"<td><a class='name' href='/c/{quote(company.ticker)}'>{escape(company.ticker)}</a>"
        f"<div class='sub'>{escape(company.name)}</div></td>"
    )


def _covered_row(company: Company, held: Holdings) -> str:
    found = held.kpis()
    chips = "".join(
        f"<span class='metric'>{source_tag(letter)}{escape(label)}</span>"
        for letter, label in [*found[:4], *[k for k in found[4:] if k[0] == "M"][:1]]
    )
    return (
        f"<tr data-href='/c/{quote(company.ticker)}'>{_company_cell(company)}"
        f"<td><span class='metric'>{source_tag('R')}{held.count('R')}</span> "
        f"<span class='metric'>{source_tag('D')}{held.count('D')}</span>"
        f"<div class='sub'>{held.quarters}Q revenue history</div></td>"
        f"<td><div class='metrics'>{chips or '<span class=sub>No company KPI on file</span>'}</div>"
        + (f"<div class='sub'>{len(found)} on file</div>" if len(found) > 5 else "")
        + f"</td><td class='sub'>{_many(held.calls, 'call')} · {_many(held.documents, 'document')}</td>"
        f"<td class='act'>{_copy(_chat_prompt(company, held), 'Copy for chat')}</td></tr>"
    )


def _watch_row(company: Company, held: Holdings) -> str:
    return (
        f"<tr data-href='/c/{quote(company.ticker)}'>{_company_cell(company)}"
        f"<td class='sub'>{held.quarters}Q ingested · Watchlist</td>"
        f"<td>{escape(company.note) or '<span class=sub>No note yet</span>'}</td>"
        f"<td class='act'>{_copy(_thesis_prompt(company, held), 'Copy thesis prompt')}</td></tr>"
    )


# Accents that stand apart from their letter.
_MARKS = re.compile("[\N{COMBINING GRAVE ACCENT}-\N{COMBINING LATIN SMALL LETTER X}]")


def _bare(text: str) -> str:
    """``text`` without accents or case, as the word index reads it: ``Itaú`` as ``itau``."""
    letters = _MARKS.sub("", unicodedata.normalize("NFD", text))
    return unicodedata.normalize("NFC", letters).lower()


@functools.cache
def _accented() -> dict[str, str]:
    """Each letter with all its accented forms."""
    out: dict[str, str] = defaultdict(str)
    for char in map(chr, range(0xC0, 0x2000)):
        letter = _bare(char)
        if len(letter) == 1 and letter != char.lower():
            out[letter] += char
    return dict(out)


# An ``s`` makes or leaves another thing: ``ROA``, "new", "interest-earning", "for sale".
_ALONE = {"news", "new", "roas", "roa", "earnings", "sales"}


def _forms(word: str) -> list[str]:
    """``word`` with its simple plural or singular: ``customer`` and ``customers``, ``tax`` and
    ``taxes``. A word of two letters stands alone (``AI``), and one of three keeps its ``s``
    (``gas``, ``EPS``)."""
    if len(word) < 3 or word in _ALONE:
        return [word]
    if word.endswith("s") and not word.endswith("ss"):
        if len(word) < 4:
            return [word]
        out = [word, word[:-1]]
        if word.endswith("ies"):
            out.append(word[:-3] + "y")
        elif re.search(r"(?:ss|x|z|ch|sh)es$", word):
            out.append(word[:-2])
        return out
    if re.search(r"[^aeiou]y$", word):
        return [word, word[:-1] + "ies"]
    return [word, word + ("es" if re.search(r"(?:s|x|z|ch|sh)$", word) else "s")]


@functools.lru_cache(maxsize=64)
def _pattern(term: str, *, whole_word: bool = False) -> re.Pattern[str]:
    """``term`` in a text whatever its accents and whatever stands between its words (``Itau``
    finds ``Itaú``, ``15-90`` finds ``15–90``). With ``whole_word``, no letter, digit or accent
    may touch it on either side, which is where the word index parts words; but a capital after a
    small letter starts a word too (``RPO`` in ``cRPO``). Each whole word also stands for its
    plural or singular (``_forms``)."""

    def spelt(word: str) -> str:
        return "".join(
            f"[{re.escape(char)}{_accented().get(char, '')}]{_MARKS.pattern}*" for char in word
        )

    def either(word: str) -> str:
        return f"(?:{'|'.join(map(spelt, _forms(word)))})"

    words = re.findall(r"\w+", _bare(term)) or [term]
    found = "(" + r"[\W_]+".join(map(either if whole_word else spelt, words)) + ")"
    if whole_word:
        inside = rf"[^\W_]|{_MARKS.pattern}"
        found = f"(?:(?<!{inside})|(?-i:(?<=[a-z])(?=[A-Z]))){found}(?!{inside})"
    return re.compile(found, re.I)


def _marked(text: str, pattern: re.Pattern[str]) -> str:
    """``text`` escaped, each match of ``pattern`` (a ``_pattern``) highlighted."""
    parts = pattern.split(text)
    return "".join(
        f"<mark>{escape(part)}</mark>" if i % 2 else escape(part) for i, part in enumerate(parts)
    )


def _excerpt(text: str, term: str, *, whole_word: bool) -> str:
    """The words around the first match, exactly as stored."""
    found = _pattern(term, whole_word=whole_word).search(text)
    at, last = found.span() if found else (0, 0)
    start, end = max(0, at - 150), min(len(text), last + 230)
    if start:
        start = text.find(" ", start, at) + 1 or start
    if end < len(text):
        end = max(text.rfind(" ", last, end), last)
    return ("…" if start else "") + text[start:end].strip() + ("…" if end < len(text) else "")


class Passage(NamedTuple):
    row: sqlite3.Row
    company: Company
    kind: str
    ended: str  # the document's period end


def _passages(
    store: KernelStore, companies: Sequence[Company], term: str
) -> tuple[list[Passage], bool]:
    """Passages of tracked companies that hold ``term``, newest filing or call first, at most
    ``COMPANY_HITS`` a company; and whether no passage was found to hold it as whole words.

    Each company's newest documents are read first, and the read stops when the page is full: a
    common word (``revenue``) is in the first few, while the word index would join every passage
    that holds it, once a company. The index then answers a rarer word or phrase from the older
    documents: a word in its plural and singular too, a phrase only as typed. Part of a word
    counts only when both find nothing: ``RPO`` is in ``corporate``, and such a hit must not take
    the place of a real one."""
    recent = [
        (facts.iso_date(doc["period_end"]) or "", doc, company)
        for company in companies
        for doc in store.documents(issuer_id=company.issuer_id, kinds=_READ_KINDS)[:SCAN_DOCUMENTS]
    ]
    recent.sort(key=lambda r: r[0], reverse=True)

    def scan(pattern: re.Pattern[str]) -> dict[int, list[Passage]]:
        found: dict[int, list[Passage]] = defaultdict(list)
        for ended, doc, company in recent:
            if sum(map(len, found.values())) >= PASSAGE_HITS:
                break
            held = found[company.issuer_id]
            if len(held) == COMPANY_HITS:
                continue
            for row in store.passages(document_id=int(doc["id"])):
                if pattern.search(str(row["text"])):
                    held.append(Passage(row, company, str(doc["kind"]), ended))
                    if len(held) == COMPANY_HITS:
                        break
        return found

    whole = _pattern(term, whole_word=True)
    found = scan(whole)
    words = re.findall(r"\w+", unicodedata.normalize("NFC", term))
    if words and sum(map(len, found.values())) < PASSAGE_HITS:
        # One quoted phrase, for separate words would match apart; or each form of a lone word.
        either = [*words, *_forms(_bare(words[0]))] if len(words) == 1 else [" ".join(words)]
        match = " OR ".join(f'"{form}"' for form in dict.fromkeys(either))
        for company in companies:
            rows = store.search_issuer_passages(match, company.issuer_id, "0000", "9999", limit=6)
            held = found[company.issuer_id]
            seen = {int(p.row["id"]) for p in held}
            held += [
                Passage(row, company, str(row["doc_kind"]), str(row["doc_period_end"]))
                for row in rows
                if int(row["id"]) not in seen and whole.search(str(row["text"]))
            ]
    if hits := _newest(found):
        return hits, False
    return _newest(scan(_pattern(term))), True


def _newest(found: Mapping[int, Sequence[Passage]]) -> list[Passage]:
    """The newest ``COMPANY_HITS`` of each company, then the newest of those for the page."""

    def order(hits: Iterable[Passage]) -> list[Passage]:
        return sorted(
            sorted(hits, key=lambda p: int(p.row["id"])), key=lambda p: p.ended, reverse=True
        )

    return order(p for hits in found.values() for p in order(hits)[:COMPANY_HITS])[:PASSAGE_HITS]


_BOUNDS = {
    "ge": "at least",
    "gt": "more than",
    "le": "at most",
    "lt": "less than",
    "eq": "about",  # met within 5% (``commitments.EQ_TOLERANCE``)
}


def said(claim: commitments.Claim) -> str:
    """Guidance in words: ``at least 9.00B USD``, ``between 4.00% and 5.00%``. A claim stored
    with no bound says so: its empty figure reads as 0."""
    low, unit = number(claim.low, claim.unit), _measure(claim.unit)
    if claim.comparator == "range" and claim.high is not None:
        return f"between {low} and {number(claim.high, claim.unit)}{unit}"
    word = _BOUNDS.get(claim.comparator)
    return f"{word} {low}{unit}" if word else "no bound on file"


def _latest(
    store: KernelStore, company: Company, metrics: Sequence[Metric]
) -> dict[tuple[str, str], tuple[str, str, str]]:
    """(key, letter) -> value, period and the segment or product it is for: the newest figure of
    that letter's own kind, so a derived Q4 never stands as the reported figure."""
    out: dict[tuple[str, str], tuple[str, str, str]] = {}
    wanted = {(m.key, m.letter) for m in metrics}
    plain = sorted({key for key, letter in wanted if letter != "M"})
    names = metric_names(store, company.issuer_id) if plain else {}
    best: dict[tuple[str, str], tuple[str, bool, bool]] = {}
    for fact in facts.get(store, company.ticker, plain).facts if plain else []:
        slot = (fact.metric_key, _letter(fact.kind, fact.metric_key, names))
        if slot not in wanted or (fact.value is None and not fact.text_value):
            continue
        dims = cast(dict[str, object], json.loads(fact.dims or "{}"))
        rank = (
            fact.period_end,
            not dims,
            issuers.single_period(company.ticker, fact.period_type, fact.metric_key),
        )
        if slot in best and best[slot] >= rank:
            continue
        best[slot] = rank
        shown = (
            number(fact.value, fact.unit) + _measure(fact.unit, fact.currency)
            if fact.value is not None
            else str(fact.text_value)[:60]
        )
        when = f"{fact.period_type or ''} {day(fact.period_end)}".strip()
        if fact.kind == "management_claim":  # the words hold the bound: "over 121%"
            shown = str(store.facts_by_id([fact.fact_id])[0]["raw_value_text"] or shown)
            when += " · management's bound or estimate"
        out[slot] = (shown, when, " · ".join(str(v) for v in dims.values()))
    if any(letter == "M" for _, letter in wanted):
        for claim in sorted(commitments.claims(store, company.ticker), key=lambda c: c.made):
            when = f"for the {claim.span} to {day(claim.target)}"
            out[(claim.metric_key, "M")] = (said(claim), when, "")
    return out


def _leading(metrics: Iterable[Metric]) -> list[Metric]:
    """A company's metrics for a search on its ticker: three of each source at a time, its own
    KPIs first, revenue ahead of the other financials."""
    taken = Counter[str]()
    ranked: list[tuple[int, int, Metric]] = []
    for metric in sorted(metrics, key=lambda m: m.key != "fin:revenue"):
        ranked.append((taken[metric.letter] // 3, "KRDMT".index(metric.letter), metric))
        taken[metric.letter] += 1
    return [metric for _, _, metric in sorted(ranked, key=lambda r: r[:2])]


def _holders(
    companies: Sequence[Company], held: Mapping[int, Holdings], term: str, *, whole_word: bool
) -> dict[int, tuple[list[Metric], bool]]:
    """By issuer: the metrics whose plain name holds every word of ``term``, and whether the
    owner's note does. A whole word may stand in its plural or singular. The stored key is not
    read: ``fin`` is in the key of every financial."""
    words = [_pattern(word, whole_word=whole_word) for word in term.split()]
    typed = set(re.findall(r"\w+", _bare(term)))

    def holds(text: str) -> bool:
        return all(word.search(text) for word in words)

    out: dict[int, tuple[list[Metric], bool]] = {}
    for company in companies:
        found = [
            m
            for m in held[company.issuer_id].metrics
            if holds(m.label + (" guidance" if m.letter == "M" else ""))
        ]
        noted = holds(company.note)
        if found or noted:
            # The metric of that very name first, so longer histories do not cut its guidance;
            # then those with the words as typed, ahead of a plural or singular.
            found.sort(
                key=lambda m: (
                    _bare(m.label) != _bare(term),
                    not typed <= set(re.findall(r"\w+", _bare(m.label))),
                )
            )
            out[company.issuer_id] = (found, noted)
    return out


def _metric_hits(
    store: KernelStore,
    companies: Sequence[Company],
    held: Mapping[int, Holdings],
    term: str,
    *,
    named: bool,
) -> tuple[list[str], int, set[int], bool]:
    """Rows for metrics and owner notes that hold ``term``, how many matched, whose, and whether
    they hold it only as part of a word. As in ``_passages``, part of a word counts only when no
    company has the word itself: ``AI`` is in ``Retained earnings``. When ``term`` is the ticker
    of ``companies`` (``named``), all that is on file for it matches."""
    part = False
    if named:
        matched = {
            c.issuer_id: (_leading(held[c.issuer_id].metrics), bool(c.note)) for c in companies
        }
    elif not (matched := _holders(companies, held, term, whole_word=True)):
        matched = _holders(companies, held, term, whole_word=False)
        part = bool(matched)
    mark = _pattern(term, whole_word=not part)
    rows: list[str] = []
    total = 0
    for company in companies:
        if company.issuer_id not in matched:
            continue
        found, noted = matched[company.issuer_id]
        cap = METRIC_HITS - noted if named else 3
        total += len(found) + noted
        who = f"<td><span class='name'>{escape(company.ticker)}</span><div class='sub'>{company.group}</div></td>"
        shown = found[:cap] if len(rows) < METRIC_HITS else []
        values = _latest(store, company, shown) if shown else {}
        for metric in shown:
            value, when, member = values.get(
                (metric.key, metric.letter), ("—", "no figure in use", "")
            )
            label = metric.label + (f" · {member}" if member else "")
            text = (
                f"{company.title}: {label} {value} ({when}; {SOURCE_TAGS[metric.letter].lower()}). "
                f"{_many(metric.periods, 'period')} on file."
            )
            rows.append(
                f"<tr data-href='/c/{quote(company.ticker)}'>{who}<td><span class='metric'>"
                f"{source_tag(metric.letter)}<span>{_marked(label, mark)}</span></span>"
                f"<div class='sub'>{_many(metric.periods, 'period')} on file</div></td>"
                f"<td class='num'><b>{escape(value)}</b><div class='sub'>{escape(when)}</div></td>"
                f"<td class='act'>{_copy(text, 'Copy')}</td></tr>"
            )
        if noted and len(rows) < METRIC_HITS:
            text = f"My {company.group.lower()} note on {company.title}: {company.note}"
            rows.append(
                f"<tr data-href='/c/{quote(company.ticker)}'>{who}<td>Your note: "
                f"{_marked(company.note, mark)}</td><td class='num sub'>"
                f"{held[company.issuer_id].quarters}Q</td><td class='act'>{_copy(text, 'Copy')}</td></tr>"
            )
    return rows[:METRIC_HITS], total, set(matched), part


def _passage_hit(hit: Passage, term: str, *, whole_word: bool) -> str:
    kind, ident = hit.kind.removeprefix(_LEGACY), int(hit.row["id"])
    where = " · ".join(
        filter(
            None,
            (
                _DOCUMENTS.get(kind, kind.replace("_", " ").capitalize()),
                day(hit.ended) or "period not stated",
                str(hit.row["speaker"] or ""),
            ),
        )
    )
    words = _excerpt(str(hit.row["text"]), term, whole_word=whole_word)
    text = f'"{words}"\n{hit.company.title} · {where} · Counterread source /s/p{ident}'
    return (
        f"<div class='hit'><div class='hit-head'><span><b>{escape(hit.company.ticker)}</b> "
        f"<a class='sub' href='/s/p{ident}'>{escape(where)}</a></span>"
        f"{_copy(text, 'Copy excerpt for chat')}</div>"
        f"<p>{_marked(words, _pattern(term, whole_word=whole_word))}</p></div>"
    )


_LEGEND = (
    "<div class='legend'>"
    + "".join(f"<span>{source_tag(k)}{escape(name)}</span>" for k, name in SOURCE_TAGS.items())
    + "</div>"
)


def explorer(store: KernelStore, root: Path, term: str = "", only: str = "") -> str:
    """What is on file for each tracked company, by list, and one search over metrics, the
    owner's notes, and filing and call passages. A ticker finds its company alone, on whichever
    list it is: ``NU`` is also in every ``revenue``."""
    term = " ".join(term.split())[:80]
    everyone = tracked(store, root)
    group = only.capitalize() if only.capitalize() in GROUPS else ""
    companies = [c for c in everyone if not group or c.group == group]
    held = {c.issuer_id: on_file(store, c) for c in companies}

    def tab(name: str) -> str:
        args = {k: v for k, v in (("list", name.lower()), ("q", term)) if v}
        count = sum(not name or c.group == name for c in everyone)
        here = " aria-current='true'" if name == group else ""
        return (
            f"<a class='k-btn k-btn-quiet k-btn-sm'{here} href='/explorer?{escape(urlencode(args))}'>"
            f"{name or 'All'} {count}</a>"
        )

    out = _title(
        "Explorer",
        "What is on file for each company you track. Search it, then copy what you need into a chat.",
        _LEGEND,
    ) + (
        "<div class='find'><form method='get' action='/explorer' role='search'>"
        + (f"<input type='hidden' name='list' value='{group.lower()}'>" if group else "")
        + f"<input type='search' name='q' value='{escape(term)}' aria-label='Search' "
        "placeholder='Search KPIs, financials, notes, filings and calls'>"
        "<button class='k-btn k-btn-quiet'>Search</button></form>"
        + "".join(tab(name) for name in ("", *GROUPS))
        + "</div>"
    )
    exact = next((c for c in everyone if _bare(c.ticker) == _bare(term)), None)
    shown = companies
    if exact and exact not in companies:
        shown = []
        there = urlencode({"list": exact.group.lower(), "q": exact.ticker})
        out += (
            f"<p class='k-empty'>{escape(exact.ticker)} is in {exact.group}, not {group}. "
            f"<a href='/explorer?{escape(there)}'>Show it in {exact.group}</a></p>"
        )
    elif len(term) == 1 and not exact:
        out += "<p class='k-empty'>Type at least two characters to search.</p>"
    elif term:
        shown = [exact] if exact else companies
        rows, total, owners, part = _metric_hits(store, shown, held, term, named=bool(exact))
        passages, recent = _passages(store, shown, term)
        if not exact:
            # Who has the word itself, or a name with a word that starts so. Only when nobody
            # does, who has it as part of a word.
            low, speakers = _bare(term), {p.company.issuer_id for p in passages}
            names = {c.issuer_id: _bare(f"{c.ticker} {c.name}") for c in companies}
            start = re.compile(rf"(?<!\w){re.escape(low)}")
            listed = {i for i, name in names.items() if start.search(name)}
            listed |= (set() if part else owners) | (set() if recent else speakers)
            listed = listed or owners | speakers | {i for i, name in names.items() if low in name}
            shown = [c for c in companies if c.issuer_id in listed]
        metric_box = (
            _grid(
                [_head("Company"), _head("Metric or note"), _head("Latest", num=True), "<th></th>"],
                rows,
            )
            if rows
            else "<p class='k-empty'>No metric or note matches.</p>"
        )
        passage_box = (
            "<div class='box'>"
            + "".join(_passage_hit(p, term, whole_word=not recent) for p in passages)
            + "</div>"
            if passages
            else "<p class='k-empty'>No filing or call passage matches.</p>"
        )
        limit = (
            f"No whole-word match. Read the newest {SCAN_DOCUMENTS} documents of each company."
            if recent
            else f"Newest first, up to {PASSAGE_HITS} excerpts"
            + (". Older documents match a phrase as typed" if re.search(r"\w\W+\w", term) else "")
        )
        count = ("No whole-word match. " if part else "") + f"{len(rows)} of {total:,}"
        out += (
            "<div class='hits'><section>"
            + _sub_head("Matching company metrics, KPIs & notes", count)
            + metric_box
            + "</section><section>"
            + _sub_head("Matching filing & earnings-call passages", limit)
            + passage_box
            + "</section></div>"
        )
    covered = [_head(h) for h in ("Company", "Financials", "KPIs & segments", "Calls & documents")]
    watched = [_head(h) for h in ("Company", "Coverage", "What you are watching")]
    for name in GROUPS:
        listed = [c for c in shown if c.group == name]
        if not listed:
            if not term and (not group or group == name):
                out += _sub_head(name) + "<p class='k-empty'>No company on this list.</p>"
            continue
        row = _watch_row if name == "Watchlist" else _covered_row
        out += _sub_head(
            f"{name} ({len(listed)})",
            "Notes only, until you move a name to Evaluation" if name == "Watchlist" else "",
        ) + _grid(
            [*(watched if name == "Watchlist" else covered), "<th></th>"],
            [row(c, held[c.issuer_id]) for c in listed],
        )
    if term and not shown and not exact:
        out += "<p class='k-empty'>No company you track matches.</p>"
    return out + drawer(
        "Coverage note",
        "Why a watchlist name shows 0Q",
        "<p>Counterread downloads filings, calls and KPIs for Portfolio and Evaluation names. A "
        "Watchlist name keeps only your note, so 0Q means not collected. It is not a zero and not "
        "a fault. Move the name to Evaluation on Home to start collection.</p>",
    )


# --- Library ---------------------------------------------------------------------------------

_REPORTS = (prebrief.KIND, loop.KIND, research.KIND)


def _push_command(ticker: str) -> str:
    return f"python -m kernel dcf push --ticker {ticker} --db <live kernel database>"


def _newest_reports(store: KernelStore, company: Company) -> dict[str, sqlite3.Row]:
    """The newest quarter's newest edition of each report kind."""
    out: dict[str, sqlite3.Row] = {}
    for row in store.artifact_list(company.issuer_id):  # newest first
        out.setdefault(str(row["kind"]), row)
    return out


def _model_cell(store: KernelStore, ticker: str) -> str:
    run = dcf.latest(store, ticker)
    state = dcf_sheets.sheet_status(store, ticker)
    if sheet := state["sheet_id"]:
        behind = state["status"] == "behind"
        return (
            f"<td data-v='{escape(str(run['observed_on']) if run else '')}'>"
            f"<a href='https://docs.google.com/spreadsheets/d/{quote(str(sheet))}/edit' target='_blank' "
            "rel='noopener noreferrer'>Google Sheet ↗</a>"
            + (" <span class='k-pill k-pill-warn'>Sheet behind</span>" if behind else "")
            + "</td>"
        )
    if run is None:
        return "<td class='sub' data-v=''>None yet</td>"
    return (
        f"<td data-v='{escape(str(run['observed_on']))}'><a href='/c/{quote(ticker)}#dcf'>"
        f"{escape(day(run['observed_on']))}</a> "
        f"{_copy(_push_command(ticker), 'Copy kernel dcf push')}</td>"
    )


def library(store: KernelStore, root: Path) -> str:
    """Company by report: the latest of each, linked to the full page."""
    rows: list[str] = []
    for company in tracked(store, root):
        if company.group == "Watchlist":
            continue
        cells, newest = "", _newest_reports(store, company)
        for kind in _REPORTS:
            row = newest.get(kind)
            cells += (
                f"<td data-v='{escape(str(row['period_end'] or ''))}'><a href='/r/{row['id']}' "
                f"title='Saved {escape(day(row['created_at']))}'>"
                f"{escape(day(row['period_end']) or 'Open')}</a></td>"
                if row
                else "<td class='sub' data-v=''>None yet</td>"
            )
        rows.append(
            f"<tr data-href='/c/{quote(company.ticker)}'>"
            + _company_cell(company).replace("<td>", f"<td data-v='{escape(company.ticker)}'>", 1)
            + f"<td>{company.group}</td>{cells}{_model_cell(store, company.ticker)}</tr>"
        )
    heads = ("Company", "List", "Pre-earnings brief", "Post-earnings readout", "Research brief")
    return _title(
        "Library", "The latest report of each kind, by the quarter it covers. Open one to read it."
    ) + (
        _grid([_head(h, sort=True) for h in (*heads, "DCF model")], rows, sort=True)
        if rows
        else "<p class='k-empty'>No company on the Portfolio or Evaluation list.</p>"
    )


# --- Trust -----------------------------------------------------------------------------------

DATA, MODEL, SOURCE, OWNER = (
    "Data error",
    "Model / mapping gap",
    "Source limit",
    "Waiting on you",
)
_BUCKETS = {
    DATA: ("k-pill-bad", "Something saved here is wrong or missing"),
    MODEL: ("k-pill-warn", "The data exists; a model or a rule does not reach it"),
    SOURCE: ("", "The outside source does not give it"),
    OWNER: ("k-pill-accent", "Needs your reason, answer or review"),
}
CORE_QUARTERS = 6  # the coverage target's floor (AGENTS.md: 6 to 8 quarters)
RESOLVED_DAYS, RUN_DAYS = 30, 7


class Issue(NamedTuple):
    bucket: str
    title: str
    scope: str
    meaning: str
    effect: str
    action: str
    technical: Sequence[str] = ()  # records and commands: shown only in the drawer
    page: str = ""  # the reader page where the owner acts, without its leading slash


def _split_quarters(store: KernelStore, companies: Sequence[Company]) -> list[Issue]:
    """One quarter saved under two dates: reports, and thesis checks."""
    split: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for company in companies:
        saved: dict[str, set[str]] = defaultdict(set)
        for row in store.artifact_list(company.issuer_id):
            if row["kind"] in {prebrief.KIND, loop.KIND} and (
                end := facts.iso_date(row["period_end"])
            ):
                saved[kind_name(row["kind"])].add(end)
        for name, ends in saved.items():
            for near in facts.quarters(ends):
                if len(near) > 1:
                    split["report"].append((company.ticker, f"{name}: {', '.join(near)}"))
        used = {end for end, _ in store.fiscal_ends(company.issuer_id)}
        for near in facts.quarters(used.union(*saved.values())):
            checked = [
                e for e in near if len(near) > 1 and store.thesis_checks(company.issuer_id, e)
            ]
            if len(checked) > 1:
                split["thesis check"].append((company.ticker, f"checks: {', '.join(checked)}"))
    return [
        Issue(
            DATA,
            f"The same quarter's {what} is saved under two dates",
            _names(t for t, _ in found),
            "The company's quarter ends on a day near the month end. One copy uses that day and one "
            "uses the month end, so there are duplicates.",
            "The page shows the newest date. The other copy can be older.",
            "Nothing now. An agent can merge the two dates.",
            [f"{t} {line}" for t, line in found],
        )
        for what, found in split.items()
    ]


def _coverage_issues(store: KernelStore, companies: Sequence[Company], root: Path) -> list[Issue]:
    out: list[Issue] = []
    broken = [
        c.ticker
        for c in companies
        if _thesis_path(c.ticker, root).is_file() and owner_thesis(c.ticker, root) is None
    ]
    if broken:
        out.append(
            Issue(
                DATA,
                f"{_many(len(broken), 'thesis file')} cannot be read",
                _names(broken),
                "The file is damaged, so the name and the rules in it are not available.",
                "Yes. The rules of these companies cannot be checked until the file is repaired.",
                "Nothing now. An agent can repair the file.",
                [str(_thesis_path(t, root)) for t in broken],
            )
        )
    blank = [c.ticker for c in companies if not c.name and c.ticker not in broken]
    if blank:
        out.append(
            Issue(
                DATA,
                f"{_many(len(blank), 'tracked company shows', 'tracked companies show')} no name",
                _names(blank),
                "A name comes from the company's thesis file, or else from SEC, Portfolio Tracker or "
                "market data. None of them has given one for these.",
                "No figure is affected. Lists show the ticker alone.",
                "Nothing now. An agent can add the name to the thesis file.",
                [f"no name in micro_thesis/holdings or issuers.name: {', '.join(blank)}"],
            )
        )
    covered = [c for c in companies if c.group != "Watchlist"]
    unchecked = [
        c.ticker
        for c in covered
        if store.artifacts_for(c.issuer_id, loop.KIND)
        and not store.thesis_periods(c.issuer_id)
        and owner_thesis(c.ticker, root) is not None
    ]
    if unchecked:
        out.append(
            Issue(
                DATA,
                f"Thesis checks are missing for {_many(len(unchecked), 'company', 'companies')}",
                _names(unchecked),
                "There is a readout and a thesis file, but no rule has a verdict.",
                "The company page cannot say whether the thesis holds.",
                "Nothing now. An agent can run the checks again.",
                [f"no judged thesis_checks row: {', '.join(unchecked)}"],
            )
        )
    short = [(c, _revenue_quarters(store, c)) for c in covered]
    short = [(c, n) for c, n in short if n < CORE_QUARTERS]
    limited = {
        c.ticker
        for c, _ in short
        if issuers.cadence(c.ticker) == "semiannual" or not issuers.is_sec_filer(c.ticker)
    }
    for bucket, part, why in (
        (
            SOURCE,
            [(c, n) for c, n in short if c.ticker in limited],
            "The company reports twice a year or does not file with the SEC, so fewer periods exist "
            "or can be collected.",
        ),
        (
            MODEL,
            [(c, n) for c, n in short if c.ticker not in limited],
            "Fewer periods of revenue are stored than the target of six to eight. The cause is not "
            "recorded: a new listing, a new name on your list, or a table that could not be read.",
        ),
    ):
        if part:
            out.append(
                Issue(
                    bucket,
                    f"Short revenue history for {_many(len(part), 'company', 'companies')}",
                    _names(c.ticker for c, _ in part),
                    why,
                    "Trends and year-over-year checks have fewer points. Missing periods show as "
                    "unavailable, never as zero.",
                    "Nothing now.",
                    [f"{c.ticker}: {_many(n, 'period')} of fin:revenue" for c, n in part],
                )
            )
    unlinked: list[str] = []
    absent: list[str] = []
    for c in covered:
        state = dcf_sheets.sheet_status(store, c.ticker)
        if state["status"] in {"pending_push", "behind"}:
            unlinked.append(c.ticker)
        elif state["latest_run"] is None:
            absent.append(c.ticker)
    if unlinked:
        out.append(
            Issue(
                MODEL,
                f"{_many(len(unlinked), 'DCF model is', 'DCF models are')} not up to date in Google Sheets",
                _names(unlinked),
                "The newest model is saved here only, or the Sheet holds an older version.",
                "Counterread uses the newest model. Only the Sheet is behind.",
                "Open the company page and press the Google Sheet button under DCF.",
                [_push_command(t) for t in unlinked],
                "library",
            )
        )
    if absent:
        out.append(
            Issue(
                MODEL,
                f"No DCF model for {_many(len(absent), 'company', 'companies')}",
                _names(absent),
                "No model has been saved for these names.",
                "Reports show no DCF value or upside for them.",
                "Open the company page to start a model when you want one.",
                [f"no series of kind dcf: {', '.join(absent)}"],
            )
        )
    return out


def _pipeline_issues(store: KernelStore, companies: Sequence[Company]) -> list[Issue]:
    out: list[Issue] = []
    marks = {
        c.ticker: sum(
            d["decided_by"] == "kernel.scale"
            and d["action"] == "reject"
            and d["retired_at"] is None
            for d in store.fact_decisions(c.issuer_id)
        )
        for c in companies
    }
    scaled = {ticker: n for ticker, n in marks.items() if n}
    if scaled:
        out.append(
            Issue(
                DATA,
                f"{_many(sum(scaled.values()), 'figure is', 'figures are')} held back for a scale error",
                _names(scaled),
                "The figure is a thousand or a million times off the company's own history.",
                "No. These figures are left out of every report until someone checks them.",
                "Open the company page to see each figure under Fact decisions.",
                [f"{t}: {n} rejected by kernel.scale" for t, n in sorted(scaled.items())],
            )
        )
    stuck = store.refusals("readout", loop.KIND)
    if stuck:
        out.append(
            Issue(
                MODEL,
                f"{_many(len(stuck), 'readout')} did not pass the fact check",
                _names(str(r["ticker"]) for r in stuck),
                "The draft held a figure that its cited source does not state, so it was not saved.",
                "Yes. The page shows the readout from before that draft, or none.",
                "Nothing now. The loop tries three times, then waits for new evidence.",
                [
                    f"{r['ticker']} {r['period_end']}: "
                    + ", ".join(
                        sorted({str(f.get("reason")) for f in json.loads(r["failures"] or "[]")})
                    )
                    for r in stuck
                ],
            )
        )
    audit = store.last_detail(guards.JOB)
    detail = cast(dict[str, Any], json.loads(audit["detail_json"] or "{}")) if audit else {}
    flagged = cast(list[dict[str, Any]], detail.get("flagged") or [])
    if flagged:
        out.append(
            Issue(
                MODEL,
                f"{_many(len(flagged), 'thesis rule')} cannot be checked on the stored figures",
                _names(str(a.get("ticker")) for a in flagged),
                "The rule names a figure that is not stored, or is stored in another form.",
                "Yes. A break of one of these rules would not be seen.",
                "Open the company page. Guard check names each rule and the reason.",
                [f"{a.get('ticker')} {a.get('rule_id')}: {a.get('verdict')}" for a in flagged],
            )
        )
    roster_run = store.last_detail("roster")
    state = store.last_run("roster")
    synced = (
        cast(dict[str, Any], json.loads(roster_run["detail_json"] or "{}")) if roster_run else {}
    )
    if state and (state["status"] != "ok" or synced.get("partial")):
        failed = state["status"] != "ok"
        out.append(
            Issue(
                SOURCE,
                "Portfolio Tracker did not answer"
                if failed
                else "Portfolio Tracker's holdings are incomplete",
                f"Last tried {_moment(state['started_at'])}",
                "Counterread could not read your holdings."
                if failed
                else "One linked account is behind, so a sale cannot be told from a gap.",
                "Your list keeps the holdings from the last good sync.",
                "Check that Portfolio Tracker is running and its accounts are linked.",
                [
                    f"roster run {state['id']}: {state['status']}",
                    *map(str, synced.get("partial") or []),
                ],
            )
        )
    return out


def _owner_issues(store: KernelStore, waiting: Mapping[str, int]) -> list[Issue]:
    out: list[Issue] = []
    for key, one, more, meaning, action in (
        (
            "trades",
            "trade has no written reason",
            "trades have no written reason",
            "Portfolio Tracker saw the trade. Your reason for it is not on record.",
            "Write one line on why you made the trade and what would prove it wrong.",
        ),
        (
            "challenges",
            "red-team challenge is open",
            "red-team challenges are open",
            "A review argued against a holding and asked you a question.",
            "Accept it, refute it with a note, or defer it once.",
        ),
        (
            "alerts",
            "disclosure change to read",
            "disclosure changes to read",
            "A company changed what it reports or how it says it.",
            "Read each change, then dismiss it.",
        ),
    ):
        if count := waiting.get(key, 0):
            out.append(
                Issue(
                    OWNER,
                    f"{count:,} {one if count == 1 else more}",
                    "In Triage",
                    meaning,
                    "No. Your process record is incomplete until you act.",
                    action,
                    page="triage",
                )
            )
    asked = [q for q in review.questions(store) if q["answer"] is None]
    if asked:
        out.append(
            Issue(
                OWNER,
                f"{_many(len(asked), 'question')} from an agent",
                "In Questions",
                "An agent needs a decision that only you can make.",
                "No. The work it asked about waits.",
                "Answer it. Nothing runs when you answer.",
                [str(q["key"]) for q in asked],
                "review",
            )
        )
    late = loop.dcf_review(store)
    if late:
        out.append(
            Issue(
                OWNER,
                f"{_many(len(late), 'DCF model needs', 'DCF models need')} your review after a print",
                _names(late),
                "New results arrived and the model could not be rebuilt by itself.",
                "Yes. The DCF value is from before the print.",
                "Open the company page and check the inputs under DCF.",
                [f"{t}: {why}" for t, why in sorted(late.items())],
            )
        )
    return out


def issues(store: KernelStore, root: Path, waiting: Mapping[str, int]) -> list[Issue]:
    """Every open issue the store can show, in the four buckets' order. ``waiting`` is the size
    of each triage queue."""
    companies = tracked(store, root)
    found = [
        *_split_quarters(store, companies),
        *_coverage_issues(store, companies, root),
        *_pipeline_issues(store, companies),
        *_owner_issues(store, waiting),
    ]
    return sorted(found, key=lambda i: list(_BUCKETS).index(i.bucket))


def _resolved(store: KernelStore) -> list[str]:
    """What was closed in the last ``RESOLVED_DAYS`` days, one line each."""
    since = (dt.datetime.now(dt.UTC) - dt.timedelta(days=RESOLVED_DAYS)).isoformat()
    closed = Counter(
        sweep.label(str(r["kind"])).capitalize()
        for r in store.alerts(open_only=False, limit=100_000)
        if str(r["resolved_at"] or "") >= since
    )
    lines = [f"{kind}: {count} closed" for kind, count in closed.most_common()]
    answered = [
        f"Answered: {q['title']}"
        for q in review.questions(store)
        if q["answer"] is not None and str(q.get("answered_at") or "") >= since
    ]
    return [*lines, *answered]


class Automation(NamedTuple):
    task: str
    title: str
    often: str
    summary: str
    steps: Sequence[tuple[str, str]]
    technical: str
    job: str = ""  # the ``runs`` job that records it, when one does
    unlogged: str = ""  # what to say when none does


AUTOMATIONS = (
    Automation(
        "counterread_loop",
        "Main research and sync loop",
        "Every 4 hours, from 01:20 PT",
        "Looks for new filings and calls, updates prices and holdings, and writes the reports that "
        "are due.",
        (
            ("Holdings and market", "updates your list, weights, prices and consensus."),
            (
                "Filings and calls",
                "downloads new SEC filings, insider trades, releases, slide decks and transcripts.",
            ),
            (
                "Disclosure sweep",
                "compares each filing and call with earlier ones and records what management promised.",
            ),
            (
                "Reports",
                "writes due pre-earnings briefs and readouts. Each must pass the fact check.",
            ),
            (
                "Once a day",
                "refreshes Risk, thesis rule checks, ratios and models that a new print changed.",
            ),
        ),
        "Task counterread_loop · run_kernel_loop.bat · python -m kernel loop · 60 minute limit",
        "earnings_loop",
    ),
    Automation(
        "counterread_backup",
        "Backup, off-site copy and restore test",
        "Every day at 02:40 PT",
        "Copies the database and its source files, sends an encrypted copy off-site, and tests that "
        "a copy can be restored. It makes no AI call.",
        (
            ("Local backup", "copies the database, source files and thesis files."),
            ("Off-site copy", "encrypts the newest backup and keeps the last 30 in Google Drive."),
            ("Restore test", "restores the newest backup once a month, checks it, and deletes it."),
            ("Health check", "looks for damage, missing files, overdue readouts and old backups."),
        ),
        "Task counterread_backup · run_kernel_backup.bat · backup.log on the host · 1 hour limit",
        unlogged="Not logged here",
    ),
    Automation(
        "counterread_eval",
        "Monthly model comparison",
        "Day 1 of each month, 20:00 PT",
        "Tests whether a cheaper or newer AI model writes reports as well as the current one. It "
        "never changes the model by itself.",
        (
            ("Freeze cases", "saves up to three real cases for each kind of report."),
            ("Write twice", "has the current model and the candidate write each case."),
            ("Judge blind", "compares each pair twice without naming the model."),
            ("Spend cap", "stops the candidate's paid calls at $25 a run."),
        ),
        "Task counterread_eval · run_kernel_eval.bat · python -m kernel eval run · 3.5 hour limit",
        modeleval.JOB,
    ),
    Automation(
        "portfolio_tracker_api",
        "Holdings and tax feed",
        "Always running",
        "A separate app on the same computer. Counterread reads your holdings from it and never "
        "writes to it.",
        (
            ("Holdings", "gives the names you own and their share of the portfolio."),
            ("Trades", "gives buys and sells, so a trade with no reason can be listed in Triage."),
            (
                "Tax lots",
                "gives account types and cost basis to Risk. They stay in memory and are not saved.",
            ),
        ),
        "Service portfolio_tracker_api · loopback only · read by roster, portfolio, decisions and risk",
        "roster",
    ),
)


class ChatTool(NamedTuple):
    tool: str
    title: str
    saves: str
    summary: str
    included: Sequence[tuple[str, str]]
    why: str
    technical: Sequence[str]


CHAT_TOOLS = (
    ChatTool(
        "ownership_disclosure_scan",
        "13F & Congress ownership scan",
        "Nothing",
        "Shows what 20 well-known growth, technology and macro investors bought and sold in the "
        "latest reported quarter, and what members of Congress reported trading.",
        (
            (
                "Agreement and divergent positioning",
                "lists the names where investors moved the same way apart from the names where some "
                "bought and others sold. Their mandates differ: a macro fund can hedge what a "
                "long-term holder adds to.",
            ),
            (
                "13F limits",
                "holdings are as of quarter end and arrive up to 45 days later. Short positions are "
                "not reported.",
            ),
            (
                "House trades",
                "are downloaded automatically from the House Clerk. A scanned paper report is "
                "listed with its link, not read.",
            ),
            (
                "Senate trades",
                "need a visible browser, because the Senate site blocks automatic downloads. If that "
                "check is skipped, the answer says the Senate was not checked.",
            ),
        ),
        "It is background on what other people did, not evidence about your companies. So it is "
        "never scheduled, and nothing from it is stored in the database.",
        (
            "src/kernel/skills/ownership-disclosure-scan/SKILL.md",
            "src/kernel/skills/ownership-disclosure-scan/scripts/ownership_scan.py 13f --all",
            "src/kernel/skills/ownership-disclosure-scan/scripts/ownership_scan.py house --days 60",
            "https://efdsearch.senate.gov/search/",
        ),
    ),
    ChatTool(
        "kernel_operate",
        "On-demand lenses & kernel jobs",
        "Reports, factors and model runs",
        "Writes a deeper review of a company, or refreshes one part of the research, when you ask.",
        (
            ("Bear case and red team", "argue against a company you hold, or the whole portfolio."),
            ("Executive pay", "reads the latest proxy statement and reviews how leaders are paid."),
            ("Research memo", "writes a full memo from the company's SEC reports."),
            (
                "Tenets",
                "proposes investing rules from your past decisions. None applies until you approve it.",
            ),
            ("Business factors", "scores what drives each company you hold."),
            (
                "DCF re-pricing",
                "previews every model on new shared assumptions, and saves only after you say yes. "
                "The Shared DCF assumptions page does this too.",
            ),
            ("Limits", "most of these use AI calls, and they do not run in the protected hours."),
        ),
        "Each job answers one question you have now, and most share your AI subscription limit with "
        "the scheduled work. Saved reports open in this reader.",
        (
            "src/kernel/skills/operate/SKILL.md",
            "python -m kernel lens bear_case|red_team|exec_pay",
            "python -m kernel research",
            "python -m kernel tenets distill",
            "python -m kernel feeds factors",
            "python -m kernel dcf shared",
            "python -m kernel dcf reprice-all",
        ),
    ),
    ChatTool(
        "process_scorecard",
        "Decision journal & process scorecard",
        "Your notes, grades and tenets",
        "Records why you made a decision before the result is known, and later compares the quality "
        "of your reasoning with the result.",
        (
            (
                "Trade notes",
                "keeps your own words. Later thoughts are added below, never over them.",
            ),
            (
                "Clarity check",
                "asks what would prove you wrong, and sends a vague note back before it is saved. "
                "You can choose to save it as it is.",
            ),
            (
                "Scorecard",
                "sorts decisions into four groups: clear or thin reasoning, ahead of or behind SPY.",
            ),
            (
                "Tenets",
                "lists your investing rules, and adds, approves or retires one when you say so.",
            ),
            ("Limits", "a decision with no grade is counted apart, not guessed."),
        ),
        "A note gets better in conversation, and only you can supply the reason. This reader shows "
        "the trades that still need one in Triage.",
        (
            "src/kernel/skills/process/SKILL.md",
            "python -m kernel decisions record|explain|revise|grade|review",
            "python -m kernel decisions scorecard",
            "python -m kernel tenets list|add|approve|reject|revert",
        ),
    ),
    ChatTool(
        "positioning_audit",
        "Ex-post positioning audit",
        "Nothing",
        "Looks back at how the portfolio really behaved, and whether your sizing decisions helped.",
        (
            (
                "Drawdown",
                "finds the largest fall in the period, the holdings that caused it, and whether it "
                "was worse than the risk model expected.",
            ),
            (
                "Sizing calls",
                "checks whether you followed through on each call, and how often it was right "
                "against SPY.",
            ),
            ("Unrecorded changes", "lists large weight changes that have no decision on file."),
            (
                "Limits",
                "it uses stored weights and prices, so a period without them is not judged. It shows "
                "percentages, never dollar amounts.",
            ),
        ),
        "Risk shows the portfolio you hold now. This judges past decisions, so it stays off that "
        "page and runs when you want a review.",
        ("python -m kernel risk audit", "src/kernel/audit.py"),
    ),
)
_WHY_RUNS = (
    "An automation is one timer on the host. Each time the main loop fires it writes many rows to "
    "the runs log: one for the pass, one for each AI call, one for each check. So the log has many "
    "more rows than there are automations, and a paused step does not mean the automation stopped."
)
_STEPS = {
    "earnings_loop": "Main loop pass",
    loop.DAILY: "Once-a-day duties",
    "llm_call": "AI call",
    "readout": "Readout fact check",
    prebrief.KIND: "Pre-earnings brief fact check",
    "roster": "Holdings sync",
    "sweep_reports": "Filing comparison",
    "tone": "Call tone score",
    "commitments": "Management promises",
    "call_kpis": "KPIs from calls",
    "deck_notes": "Slide deck notes",
    guards.JOB: "Thesis rule audit",
    modeleval.JOB: "Model comparison",
    ownerbar.JOB: "Report grade",
    "style_drift_grade": "Style review grade",
    "decision_clarity_eval": "Decision note test",
    extract.TEXT_ONLY_JOB: "Release with no table",
}
_FINE = "Completed"
_STATUSES = {
    "ok": _FINE,
    "saved": _FINE,
    "reused": _FINE,
    "extracted": _FINE,
    "graded": _FINE,
    extract.TEXT_ONLY: _FINE,  # read again: it holds no table
    "partial": "Partial pass",
    "refused": "Sent back for rewrite",
    "gate_refused": "Sent back for rewrite",
    "quota": "Quota pause",
    "running": "Running",
    "skipped": "Skipped",
}
_FAILED = {  # what ``failed`` means for a job where it is not a step that stopped
    "llm_call": "No answer",
    "decision_clarity_eval": "Below the bar",
}


def step_name(job: str) -> str:
    head = job.partition(":")[0]
    if head == "dcf_sheet":
        return "Google Sheet sync"
    return _STEPS.get(head) or head.replace("_", " ").capitalize()


def plain_status(row: Mapping[str, Any] | sqlite3.Row, job: str = "") -> str:
    """A run's status in plain words; a status this page does not know did not finish. A pass
    whose AI calls met the subscription limit is a quota pause, whatever status it ended in. An
    AI call's own row keeps its cause in ``reason_code``, which ``KernelStore.runs`` does not
    return, so a failed call is only said to have given no answer."""
    status, text = str(row["status"]), str(row["detail_json"] or "{}")
    if _STATUSES.get(status) == _FINE:
        return _FINE
    loaded: object = json.loads(text)
    detail = cast(dict[str, object], loaded) if isinstance(loaded, dict) else {}
    reason = str(detail.get("reason") or "")
    if reason.startswith("quota") or "LLMError: quota" in text:
        return _STATUSES["quota"]
    if status == "failed" and job in _FAILED:
        return _FAILED[job]
    return _STATUSES.get(status) or _STATUSES.get(reason, "Did not finish")


def _status_html(said_: str) -> str:
    if said_ in {_FINE, "Running", "Skipped"}:
        return escape(said_)
    tone = "" if said_ == _STATUSES["refused"] else " k-pill-warn"
    return f"<span class='k-pill{tone}'>{escape(said_)}</span>"


def _last_result(store: KernelStore, task: Automation) -> str:
    if not task.job:
        return f"{escape(task.unlogged)}<div class='sub'>It keeps its own log on the host</div>"
    last, detail = store.last_run(task.job), store.last_detail(task.job)
    if last is None or detail is None:
        return "No run on file"
    row = {**last, "detail_json": detail["detail_json"]}
    if task.job == "roster":
        shown = "Answered" if row["status"] == "ok" else _status_html("Did not answer")
    else:
        shown = _status_html(plain_status(row))
    return f"{shown}<div class='sub'>{escape(_moment(row['started_at']))}</div>"


def _panel(ident: str, kicker: str, title: str, body: str) -> str:
    """Side-panel content, inert until its row is pressed."""
    return (
        f"<template id='{ident}' data-kicker='{escape(kicker)}' data-title='{escape(title)}'>"
        f"{body}</template>"
    )


def _automations(store: KernelStore) -> str:
    rows: list[str] = []
    panels: list[str] = []
    for task in AUTOMATIONS:
        ident = f"panel-{task.task}"
        rows.append(
            f"<tr data-panel='{ident}'><td><button type='button' class='row'>{escape(task.title)}"
            f"</button><div class='sub'>{escape(task.task)}</div></td><td>{escape(task.often)}</td>"
            f"<td>{_last_result(store, task)}</td><td class='sub'>{escape(task.summary)}</td></tr>"
        )
        steps = "".join(f"<li><b>{escape(a)}:</b> {escape(b)}</li>" for a, b in task.steps)
        panels.append(
            _panel(
                ident,
                f"Scheduled automation · {task.often}",
                task.title,
                f"<p>{escape(task.summary)}</p><h3>What is included</h3>"
                f"<ul class='check-list'>{steps}</ul>"
                f"<h3>Why runs are not scheduled tasks</h3><p>{escape(_WHY_RUNS)}</p>"
                + drawer(
                    "Technical details", "Task and command", f"<p>{escape(task.technical)}</p>"
                ),
            )
        )
    return (
        _sub_head(
            f"Scheduled Automations ({len(AUTOMATIONS)})",
            "The timers on the host. Press one to see what it does.",
        )
        + _grid(
            [_head(h) for h in ("Automation", "How often", "Last result", "What it does")], rows
        )
        + "".join(panels)
    )


def _chat_tools() -> str:
    rows: list[str] = []
    panels: list[str] = []
    for tool in CHAT_TOOLS:
        ident = f"panel-{tool.tool}"
        rows.append(
            f"<tr data-panel='{ident}'><td><button type='button' class='row'>{escape(tool.title)}"
            f"</button><div class='sub'>{escape(tool.tool)}</div></td><td>{escape(tool.saves)}</td>"
            f"<td class='sub'>{escape(tool.summary)}</td></tr>"
        )
        included = "".join(f"<li><b>{escape(a)}:</b> {escape(b)}</li>" for a, b in tool.included)
        lines = "".join(f"<li><code>{escape(line)}</code></li>" for line in tool.technical)
        panels.append(
            _panel(
                ident,
                "Chat-only tool · On request",
                tool.title,
                f"<p>{escape(tool.summary)}</p><h3>What is included</h3>"
                f"<ul class='check-list'>{included}</ul>"
                f"<h3>Why it stays in chat</h3><p>{escape(tool.why)}</p>"
                + drawer("Technical details", "Skill and commands", f"<ul>{lines}</ul>"),
            )
        )
    return (
        _sub_head(
            f"Chat-only & On-demand Tools ({len(CHAT_TOOLS)})",
            "These never run on a timer. Ask for one in chat; press one to see what it does.",
        )
        + _grid([_head(h) for h in ("Tool", "What it saves", "What it does")], rows)
        + "".join(panels)
    )


def _run_log(store: KernelStore, companies: Sequence[Company]) -> str:
    since = (dt.datetime.now(dt.UTC) - dt.timedelta(days=RUN_DAYS)).isoformat(timespec="seconds")
    found = [
        (job, row)
        for job in (*_STEPS, *(f"dcf_sheet:{c.ticker}" for c in companies))
        for row in store.runs(job, since=since)
    ]
    note = "Steps inside the automations above, not separate tasks"
    head = _sub_head(f"Recent Step & Call Logs ({RUN_DAYS} days)", note)
    if not found:
        return head + f"<p class='k-empty'>No step was logged in the last {RUN_DAYS} days.</p>"
    grouped: dict[tuple[str, str], tuple[int, str]] = {}
    for job, row in found:
        slot = (step_name(job), plain_status(row, job))
        held, last = grouped.get(slot, (0, ""))
        grouped[slot] = (held + 1, max(last, str(row["started_at"])))
    stored = Counter((job, str(row["status"])) for job, row in found)
    rows = [
        f"<tr><td class='name'>{escape(step)}</td><td>{_status_html(text)}</td>"
        f"<td class='num'>{held:,}</td><td class='sub'>{escape(_moment(last))}</td></tr>"
        for (step, text), (held, last) in sorted(grouped.items())
    ]
    raw = "".join(
        f"<li><code>{escape(job)}</code> {escape(status)}: {count:,}</li>"
        for (job, status), count in sorted(stored.items())
    )
    meanings = (
        "<p><b>Quota pause:</b> the AI subscription limit was reached; the next pass tries again. "
        "<b>Sent back for rewrite:</b> a draft did not pass the fact check. <b>Partial pass:</b> "
        "some items finished and some wait for the next pass. <b>Did not finish:</b> the step "
        "stopped, and the next pass tries it again. <b>No answer:</b> an AI call failed. The cause "
        "is stored but not shown here, and it can be the subscription limit. <b>Below the bar:</b> "
        "a test ran and some cases did not pass.</p>"
    )
    return (
        head
        + _grid(
            [_head("Step"), _head("Status"), _head("Count", num=True), _head("Last seen")], rows
        )
        + drawer("Methodology", "What each status means", meanings)
        + drawer("Technical details", "Job names and stored statuses", f"<ul>{raw}</ul>")
    )


def trust(store: KernelStore, root: Path, waiting: Mapping[str, int]) -> str:
    """What is wrong, what a source does not give, what waits for the owner, what runs, and what
    runs only when asked in chat."""
    found = issues(store, root, waiting)
    closed = _resolved(store)
    cells = "".join(
        f"<div><dt>{escape(bucket)}</dt><dd>{sum(i.bucket == bucket for i in found)}</dd>"
        f"<dd class='sub'>{escape(about)}</dd></div>"
        for bucket, (_, about) in _BUCKETS.items()
    )
    rows: list[str] = []
    panels: list[str] = []
    for n, issue in enumerate(found):
        ident = f"panel-issue-{n}"
        rows.append(
            f"<tr data-panel='{ident}'><td><span class='k-pill {_BUCKETS[issue.bucket][0]}'>"
            f"{escape(issue.bucket)}</span></td><td><button type='button' class='row'>"
            f"{escape(issue.title)}</button><div class='sub'>{escape(issue.scope)}</div></td>"
            f"<td class='sub'>{escape(issue.action)}</td></tr>"
        )
        body = "".join(
            f"<h3>{label}</h3><p>{escape(text)}</p>"
            for label, text in (
                ("What this means", issue.meaning),
                ("Does it affect your reports?", issue.effect),
                ("What to do", issue.action),
            )
        )
        if issue.page:
            body += f"<p><a class='k-btn k-btn-quiet k-btn-sm' href='/{issue.page}'>Open the page</a></p>"
        if issue.technical:
            lines = "".join(f"<li><code>{escape(line)}</code></li>" for line in issue.technical)
            body += drawer("Technical details", "Records and commands", f"<ul>{lines}</ul>")
        panels.append(_panel(ident, issue.bucket, issue.title, body))
    listed = "".join(f"<li>{escape(line)}</li>" for line in closed)
    return (
        _title(
            "Trust",
            "What is wrong, what a source does not give, what waits for you, and what runs.",
        )
        + f"<dl class='strip'>{cells}<div><dt>Resolved</dt><dd>{len(closed)}</dd>"
        f"<dd class='sub'>Closed in the last {RESOLVED_DAYS} days</dd></div></dl>"
        + _sub_head(f"Open issues ({len(found)})", "Press one to see what it means and what to do.")
        + (
            _grid([_head(h) for h in ("Kind", "Issue", "What to do")], rows) + "".join(panels)
            if rows
            else "<p class='k-empty'>No open issue was found in the stored records.</p>"
        )
        + (
            drawer(
                "Supporting data",
                f"Resolved in the last {RESOLVED_DAYS} days",
                f"<ul>{listed}</ul>",
            )
            if closed
            else ""
        )
        + _automations(store)
        + _chat_tools()
        + _run_log(store, tracked(store, root))
    )
