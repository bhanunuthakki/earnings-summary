"""Option B v4 pages: Home, the company hub, the report layout with its reading spine,
Explorer, Library and Trust.

Each page function returns HTML for ``reader._page``. Nothing here writes. Every read is a
``KernelStore`` method, and every reported figure shown comes from ``facts.get``, the one
resolver. Prices, weights and models are ``series`` rows, each with its date.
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
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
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
    dcf_judge,
    dcf_sheets,
    dcf_tier,
    decisions,
    extract,
    facts,
    guards,
    ir_docs,
    issuers,
    loop,
    modeleval,
    ownerbar,
    portfolio,
    prebrief,
    research,
    review,
    risk,
    roster,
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
    acquire.ANNUAL_EXHIBIT_KIND: "Annual report exhibit",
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
    sign already, and a ratio or a count has nothing."""
    if unit in _PERCENT:
        return ""
    named = calc.measure(unit, currency) or ""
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


def column(
    label: str, *, num: bool = False, sort: bool = False, first: str = "", tip: str = ""
) -> str:
    """A header cell. ``first`` is the order (``ascending`` or ``descending``) the rows come in."""
    cls = " class='num'" if num else ""
    cls += f" title='{escape(tip)}'" if tip else ""
    if not sort:
        return f"<th{cls}>{escape(label)}</th>"
    return (
        f"<th{cls} aria-sort='{first or 'none'}'>"
        f"<button type='button' class='th'>{escape(label)}</button></th>"
    )


def grid(
    heads: Sequence[str], rows: Sequence[str], *, sort: bool = False, cls: str = "", name: str = ""
) -> str:
    """The one data table. ``name`` ties it to its filter pills and search box, and adds the line
    shown when they leave no row."""
    marks = (" data-sort" if sort else "") + (f" data-filter-table='{name}'" if name else "")
    return (
        f"<div class='box'><table class='tbl{' ' + cls if cls else ''}'{marks}><thead><tr>"
        f"{''.join(heads)}</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
        + ("<p class='k-empty' data-filter-empty hidden>No company matches.</p>" if name else "")
    )


def empty(line: str) -> str:
    return f"<p class='k-empty'>{escape(line)}</p>"


def pct(value: object, signed: bool = True, digits: int = 1) -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return "—"
    return f"{value:+.{digits}f}%" if signed else f"{value:.{digits}f}%"


def cell_grid(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    """A plain table inside a box or a drawer, from cells already escaped. A cell that starts
    with '#' is a figure, and its header takes the same side."""
    if not rows:
        return empty("None.")
    head = "".join(
        column(h, num=any(len(r) > i and r[i].startswith("#") for r in rows))
        for i, h in enumerate(headers)
    )
    body = "".join(
        "<tr>"
        + "".join(
            f"<td class='num'>{c[1:]}</td>" if c.startswith("#") else f"<td>{c}</td>" for c in r
        )
        + "</tr>"
        for r in rows
    )
    slim = " slim" if len(headers) < 4 else ""
    return (
        f"<div class='scroll'><table class='tbl dense{slim}'><thead><tr>{head}</tr></thead>"
        f"<tbody>{body}</tbody></table></div>"
    )


def _title(title: str, lede: str, aside: str = "") -> str:
    return (
        f"<div class='head-row'><div class='k-doc-mast'><h1 class='k-section-title'>{escape(title)}"
        f"</h1><p class='lede'>{escape(lede)}</p></div>{aside}</div>"
    )


def sub_head(title: str, note: str = "") -> str:
    return f"<div class='sec-head'><h2>{escape(title)}</h2><span class='sub'>{escape(note)}</span></div>"


def tile(label: str, value: str, note: str = "", attrs: str = "") -> str:
    """One cell of a stat strip. ``value`` and ``note`` are HTML."""
    return (
        f"<div{attrs}><dt>{escape(label)}</dt><dd>{value}</dd>"
        + (f"<dd class='sub'>{note}</dd>" if note else "")
        + "</div>"
    )


def copy_button(text: str, label: str) -> str:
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
    noted: dict[str, list[str]] = defaultdict(list)
    for name in roster.LISTS:
        for row in store.owner_list(name):
            noted[str(row["ticker"])].append(str(row["note"] or "").strip())
    stored_names = store.issuer_names()
    out: list[Company] = []
    for ticker, group in roster.groups(store).items():
        issuer_id = store.issuer_id(ticker)
        assert issuer_id is not None
        owner = owner_thesis(ticker, root)
        name = str(owner.document.get("name") or "").strip() if owner else ""
        name = name or stored_names.get(issuer_id, "")
        notes = dict.fromkeys(note for note in noted[ticker] if note)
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


# --- one company's standing: what Home and the hub both show ----------------------------------

_TONE = {
    "watch": "warn",
    "pressured": "warn",
    "broken": "bad",
    "missed": "bad",
    "refused": "bad",
    "naked_position": "bad",
}
PRESSED = {"broken", "pressured"}
STRETCHED = -0.20  # a DCF this far below the price
_CASES = ("broken", "pressured", "watch", "intact")  # the order a sort by thesis gives
_VERDICTS = {  # a rule's stored verdict, its words, in the order a sort by state gives
    "broken": "broken",
    "watch": "on watch",
    "met": "met",
    "cannot_judge": "not judged",
}


def pill(status: str | None) -> str:
    """A badge for an exception; a normal or neutral state is plain text."""
    label = escape((status or "none").replace("_", " "))
    tone = _TONE.get(status or "")
    if tone is None:
        return f"<span class='k-state'>{label}</span>"
    return f"<span class='k-pill k-pill-{tone}'>{label}</span>"


def money(value: float | None, currency: object = None) -> str:
    """A per-share figure in its quote currency: ``$41.69``, ``HKD 38.10``."""
    if value is None:
        return "—"
    named = str(currency or "USD")
    return (
        ("-" if value < 0 else "") + ("$" if named == "USD" else f"{named} ") + f"{abs(value):,.2f}"
    )


def _signed(ratio: float) -> str:
    return f"{ratio * 100:+.1f}%"


def short_day(text: object) -> str:
    try:
        found = dt.date.fromisoformat(str(text or "")[:10])
    except ValueError:
        return str(text or "")
    return f"{found:%b} {found.day}"


def month(end: object) -> str:
    """The quarter a period end names: ``2026-11-01`` of a 52-week filer is ``Oct 2026``."""
    try:
        return f"{facts.effective_month_end(str(end)):%b %Y}"
    except ValueError:
        return ""


class Standing(NamedTuple):
    """The stored state of one company. An absent part is None and shows as a dash, never 0."""

    price: sqlite3.Row | None
    run: sqlite3.Row | None  # the newest DCF
    case: str | None
    rules: Counter[str]  # verdict -> how many rules, at the last judged quarter
    checked: str  # that quarter, or empty
    reports: dict[str, sqlite3.Row]  # the newest of each kind
    review: dcf.Review | None = None  # whether the DCF may be used; None without a DCF

    @property
    def unreviewed(self) -> bool:
        """The DCF is far from the price with no valid sign-off, so nothing here compares it with
        the price, as on Risk."""
        return self.review is not None and self.review.state == "unreviewed"

    @property
    def currency(self) -> str:
        """A DCF is stated per traded share, so in the price's currency."""
        return str((self.price["currency"] if self.price else None) or "USD")

    @property
    def base(self) -> float | None:
        return float(self.run["value"]) if self.run else None

    @property
    def gap(self) -> float | None:
        """DCF / price - 1: above zero the DCF is above the price. A share cannot lose more than
        its price, so the gap stops at -100%, as on Risk. None for an ``unreviewed`` DCF, and
        for one with no usable price."""
        if self.base is None or self.price is None or not self.price["value"] or self.unreviewed:
            return None
        if self.review is not None and self.review.price is None:
            return None
        return max(-1.0, self.base / float(self.price["value"]) - 1)

    def counts(self) -> str:
        return " · ".join(f"{self.rules[k]} {words}" for k, words in _VERDICTS.items())


def _rule_lines(store: KernelStore, issuer_id: int, end: str) -> list[sqlite3.Row]:
    """The quarter's verdict of each rule, without the case line."""
    return [
        row
        for row in store.thesis_checks(issuer_id, end)
        if not str(row["line_key"]).startswith(thesis.CASE)
    ]


def standing(store: KernelStore, issuer_id: int, ticker: str) -> Standing:
    prices = store.series(f"price:{ticker}", latest_only=True)
    periods = store.thesis_periods(issuer_id)
    lines = store.thesis_checks(issuer_id, periods[0]) if periods else []
    case = next((str(r["status"]) for r in lines if r["line_key"] == thesis.CASE), None)
    rules = Counter(
        str(r["status"])
        for r in (_rule_lines(store, issuer_id, periods[0]) if periods else [])
        if not str(r["line_key"]).endswith(thesis.EX_ITEMS_BASIS)
    )
    run = dcf.latest(store, ticker)
    return Standing(
        prices[0] if prices and prices[0]["value"] is not None else None,
        run,
        case,
        rules,
        periods[0] if periods else "",
        _newest_reports(store, issuer_id),
        dcf.review_state(store, run, dt.date.today().isoformat()) if run else None,
    )


class DcfMark(NamedTuple):
    """One thing to know before a DCF is used: a badge, and why in one sentence."""

    label: str
    why: str
    tone: str = ""  # a pill's tone; empty is a normal state, in plain text

    @property
    def html(self) -> str:
        look = f"k-pill k-pill-{self.tone}" if self.tone else "k-state"
        return f"<span class='{look}' title='{escape(self.why)}'>{escape(self.label)}</span>"


def review_mark(review: dcf.Review | None) -> DcfMark | None:
    """The owner-review state of a DCF; None for one that needs no review."""
    if review is None or review.state == "ok":
        return None
    why = re.sub(r" \[s:\d+\]", "", review.why)
    why = why[:1].upper() + why[1:] + "."
    if review.state == "unreviewed":
        return DcfMark("Not reviewed", f"{why} It is left out of every comparison.", "warn")
    if review.state == "cannot_judge":
        return DcfMark("No price to judge", why, "warn")
    return DcfMark("Signed off", why)


def _end_value_mark(run: sqlite3.Row) -> DcfMark | None:
    """The base case's exit multiple when a test of it asks for a second look."""
    found = dcf.terminal_checks(json.loads(run["detail_json"] or "{}"))
    if found is None or "REVIEW" not in (found["implied_g_check"], found["fade_check"]):
        return None
    why: list[str] = []
    if found["implied_g_check"] == "REVIEW":
        why.append(
            f"needs {found['implied_g']:.1%} growth for ever, which is above the Treasury yield"
        )
    if found["fade_check"] == "REVIEW":
        low, high = found["fade_low"], found["fade_high"]
        why.append(f"is outside the {low:.1f}x to {high:.1f}x that slowing growth supports")
    assumed = " Part of this test uses standard assumptions." if found["assumed"] else ""
    text = f"The {found['exit_multiple']:.1f}x exit multiple {' and '.join(why)}.{assumed}"
    return DcfMark("End value to review", text, "warn")


UNPROVEN = "Grade: cleared, author not recorded"


def _grade_mark(store: KernelStore, ticker: str) -> DcfMark:
    """The latest grade of the workbook by the independent judge."""
    held = dcf_judge.standing(store, ticker)
    if held is None:
        return DcfMark("Not graded", "No independent grade of the workbook is stored.")
    mark = _mark_of(held)
    if held.earlier is None:
        return mark
    # The latest check decides the badge; the grade before it stands beside it, never in its place.
    before, was = _mark_of(held.earlier), held.earlier.result.replace("_", " ")
    label = mark.label if held.detail["as_stored"] else "Grade: for an edited file"
    said = f"earlier grade: {was}" if held.earlier.valid else "earlier grade out of date"
    why = f"{mark.why} That does not clear this DCF. The grade before it: {before.why}"
    return DcfMark(f"{label} ({said})", why, "bad" if before.tone == "bad" else mark.tone)


def _mark_of(held: dcf_judge.Standing) -> DcfMark:
    result, reason = held.result, str(held.detail["reason"]).replace("_", " ")
    words = re.sub(r" \[s:\d+\]", "", held.words)
    why = f"Workbook {words}. {reason[:1].upper()}{reason[1:]}."
    if not held.valid:
        return DcfMark("Grade out of date", f"{why} It was {result.replace('_', ' ')}.")
    if result == "cleared":
        unproven = held.detail.get("author_known") is False
        return DcfMark(UNPROVEN, why, "warn") if unproven else DcfMark("Grade: cleared", why)
    if result == "hold":
        return DcfMark("Grade: on hold", why, "warn")
    open_ = Counter(str(f["severity"]) for _, f in dcf_judge.open_findings(held.detail))
    count = ", ".join(f"{open_[k]} {k}" for k in ("P0", "P1") if open_[k])
    return DcfMark(f"Grade: not cleared{f' ({count} open)' if count else ''}", why, "bad")


_TIER_NAMES = {
    "tier_a": "Tier A",
    "tier_a_pending": "Tier A pending",
    "tier_b": "Tier B",
    "none": "No DCF needed",
}
_TIER_WHY = {
    "tier_a": "The model is built on the drivers this company reports.",
    "tier_a_pending": "It needs a model built on its own drivers. No list of those drivers is "
    "stored yet, so it has the standard workbook at most.",
    "tier_b": "The standard five-tab workbook is enough.",
    "none": "No model is asked for.",
}


def tier_marks(tier: dcf_tier.Tier) -> list[DcfMark]:
    """The kind of DCF a company needs, and a badge when the owner chose it."""
    state = tier.state
    pending = "accent" if state == "tier_a_pending" else ""
    marks = [DcfMark(_TIER_NAMES[state], _TIER_WHY[state], pending)]
    if tier.override:
        usual = _TIER_NAMES[dcf_tier.OF_LIST.get(tier.group, "none")]
        since, why = day(tier.override["at"]), tier.override["reason"]
        words = f"You set this on {since}: {why}. The {tier.group or 'usual'} default is {usual}."
        marks.append(DcfMark("Set by you", words, "accent"))
    return marks


def dcf_marks(
    store: KernelStore, ticker: str, run: sqlite3.Row, review: dcf.Review | None
) -> list[DcfMark]:
    """The review state, the end-value test and the grade of the latest DCF, in that order."""
    found = (review_mark(review), _end_value_mark(run), _grade_mark(store, ticker))
    return [m for m in found if m is not None]


def dcf_change(run: sqlite3.Row, currency: str) -> str:
    """Why the value moved from the run before it, in one line; empty when no bridge is stored."""
    moved = cast(dict[str, Any], json.loads(run["detail_json"] or "{}").get("changes") or {})
    if not moved:
        return ""
    before, after = float(moved["before"]), float(moved["after"])
    since = f"the run of {day(moved['from_on'])}"
    if not (steps := cast(list[dict[str, Any]], moved["steps"])):
        return f"The value did not move from {since}."
    most = max(steps, key=lambda s: abs(float(s["effect"])))
    effect = float(most["effect"])
    return (
        f"The value moved from {money(before, currency)} to {money(after, currency)} since {since}. "
        f"Largest step: {str(most['label']).lower()}, {'+' if effect >= 0 else ''}"
        f"{money(effect, currency)}."
    )


def dcf_summary(store: KernelStore, issuer_id: int, ticker: str) -> str:
    """The head of the hub's DCF section: a problem with the model is never only in the closed
    workbench below it."""
    state = standing(store, issuer_id, ticker)
    tier = dcf_tier.of(store, ticker)
    if state.run is None and tier.tier == "none" and not tier.override:
        return ""
    marks = tier_marks(tier)
    if state.run is not None:
        marks += dcf_marks(store, ticker, state.run, state.review)
    lines = "".join(
        f"<li>{mark.html} <span class='sub'>{escape(mark.why)}</span></li>" for mark in marks
    )
    change = dcf_change(state.run, state.currency) if state.run is not None else ""
    return (
        f"<div class='box pad add-row'><ul class='check-list'>{lines}</ul>"
        + (f"<p class='sub'>{escape(change)}</p>" if change else "")
        + "</div>"
    )


def next_print(store: KernelStore, ticker: str) -> tuple[str, bool] | None:
    """The day of the coming print, and whether it is an estimate; None when there is no date, or
    when that quarter's release is already in."""
    plan = prebrief.schedule(store, ticker)
    if plan is None or prebrief.printed(store, plan):
        return None
    return plan.expected_print, plan.year_ago_accepted != "issuer_calendar"


def forward_pe(store: KernelStore, ticker: str) -> tuple[float, str] | None:
    """The stored forward P/E and its day: the kernel's own while it is fresh, else the
    publisher's as Risk reads it (none for a name that reports in another currency), else the
    kernel's older one."""
    today = dt.date.today()
    own = store.series(f"valuation:{ticker}:forward_pe", latest_only=True)
    kept = (float(own[0]["value"]), str(own[0]["observed_on"])) if own and own[0]["value"] else None
    fresh = (today - dt.timedelta(days=risk.KERNEL_RATIO_DAYS)).isoformat()
    if kept and kept[1] >= fresh:
        return kept
    published = store.series(f"multiples:{ticker}", latest_only=True)
    if published:
        alone = {ticker: {"value": 1.0, "detail_json": None}}
        found = risk.duration(store, alone, today.isoformat())["rows"][0]["forward_pe"]
        if found:
            return float(found), str(published[0]["observed_on"])
    return kept


def fit_cell(store: KernelStore, ticker: str) -> str:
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
        f"<td class='num' data-v='{float(row['value'])}' "
        f"title='{escape(why)} · {escape(str(row['observed_on']))}'>"
        f"{float(row['value']):.2f} <small class='k-label'>{escape(str(got.get('tone', '')))}"
        f"{partial}</small></td>"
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


_STORED_KEY = (  # a metric key, with one member of a dimensioned series: ``[product=Cloud]``
    r"(?:fin|calc|kpi|claim|legacy|seg|segment|geo|basis|ex_items):[\w.:-]*\w"
    r"(?:\[[^\[\]=;]+=[^\[\]=;]*(?:;[^\[\]=;]+=[^\[\]=;]*)*\])?"
)
_STORED_WORDS = re.compile(
    r"(?P<url>https?://[^\s\[\]<>]+)"
    r"|\[(?P<kind>[sfpd]):(?P<ident>[0-9]+)\]"
    # a formula by its key or its bare id (``yoy@1:fin:revenue``), else one metric key
    r"|(?<!\w)(?P<key>(?:calc:[a-z]\w*(?:@[0-9]+)?|[a-z]\w*@[0-9]+)"
    r"(?::[0-9]+|:[a-z]\w*@[0-9]+)*"
    rf"(?::{_STORED_KEY}(?:[/,+]{_STORED_KEY})*)?(?![\w.:-]*\w)|{_STORED_KEY})"
    r"|\bno kernel (?P<lacks>formula|metric)\b"
    # a code stands alone: it is never part of a path, a file name or an address
    r"|(?<![\w/.:@=-])(?P<code>[a-z0-9]+(?:_[a-z0-9]+)+)(?![\w/@=-]|[.:]\w)"
)


def plain_text(text: str, names: Mapping[str, str] | None = None) -> str:
    """A stored finding, reason or note as HTML in plain words: a metric key by its name
    (``names`` is ``metric_names``), a cite as a link to its source, and a code such as
    ``not_disclosed`` with spaces. Everything taken from ``text`` is escaped."""

    def worded(found: re.Match[str]) -> str:
        if found["ident"]:
            return f"<a href='/s/{found['kind']}{found['ident']}'>source</a>"
        if found["key"]:
            return escape(re.sub(r"@[0-9]+", "", metric_name(found["key"], names=names)))
        if found["lacks"]:
            return f"no {found['lacks']}"
        return escape(found["url"] or found["code"].replace("_", " "))

    out, at = "", 0
    for found in _STORED_WORDS.finditer(text):
        out += escape(text[at : found.start()]) + worded(found)
        at = found.end()
    return out + escape(text[at:])


def stored_text(text: str, plain: str) -> str:
    """The exact stored words for a Technical details drawer; nothing when ``plain``
    (from ``plain_text``) already shows them as they are."""
    return "" if plain == escape(text) else f"<p><code class='wrap'>{escape(text)}</code></p>"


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
        f"<td class='act'>{copy_button(_chat_prompt(company, held), 'Copy for chat')}</td></tr>"
    )


def _watch_row(company: Company, held: Holdings) -> str:
    return (
        f"<tr data-href='/c/{quote(company.ticker)}'>{_company_cell(company)}"
        f"<td class='sub'>{held.quarters}Q ingested · Watchlist</td>"
        f"<td>{escape(company.note) or '<span class=sub>No note yet</span>'}</td>"
        f"<td class='act'>{copy_button(_thesis_prompt(company, held), 'Copy thesis prompt')}</td></tr>"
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
                f"<td class='act'>{copy_button(text, 'Copy')}</td></tr>"
            )
        if noted and len(rows) < METRIC_HITS:
            text = f"My {company.group.lower()} note on {company.title}: {company.note}"
            rows.append(
                f"<tr data-href='/c/{quote(company.ticker)}'>{who}<td>Your note: "
                f"{_marked(company.note, mark)}</td><td class='num sub'>"
                f"{held[company.issuer_id].quarters}Q</td><td class='act'>{copy_button(text, 'Copy')}</td></tr>"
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
        f"{copy_button(text, 'Copy excerpt for chat')}</div>"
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
            grid(
                [
                    column("Company"),
                    column("Metric or note"),
                    column("Latest", num=True),
                    "<th></th>",
                ],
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
            + sub_head("Matching company metrics, KPIs & notes", count)
            + metric_box
            + "</section><section>"
            + sub_head("Matching filing & earnings-call passages", limit)
            + passage_box
            + "</section></div>"
        )
    covered = [column(h) for h in ("Company", "Financials", "KPIs & segments", "Calls & documents")]
    watched = [column(h) for h in ("Company", "Coverage", "What you are watching")]
    for name in GROUPS:
        listed = [c for c in shown if c.group == name]
        if not listed:
            if not term and (not group or group == name):
                out += sub_head(name) + "<p class='k-empty'>No company on this list.</p>"
            continue
        row = _watch_row if name == "Watchlist" else _covered_row
        out += sub_head(
            f"{name} ({len(listed)})",
            "Notes only, until you move a name to Evaluation" if name == "Watchlist" else "",
        ) + grid(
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


def _newest_reports(store: KernelStore, issuer_id: int) -> dict[str, sqlite3.Row]:
    """The newest quarter's newest edition of each report kind."""
    out: dict[str, sqlite3.Row] = {}
    for row in store.artifact_list(issuer_id):  # newest first
        out.setdefault(str(row["kind"]), row)
    return out


def _sheet_link(sheet: object, label: str, cls: str = "") -> str:
    """The model in Google Sheets, in a tab of its own."""
    look = f"class='{cls}' " if cls else ""
    return (
        f"<a {look}href='https://docs.google.com/spreadsheets/d/{quote(str(sheet))}/edit' "
        f"target='_blank' rel='noopener noreferrer'>{label} ↗</a>"
    )


def _model_cell(store: KernelStore, ticker: str, *, short: bool = False) -> str:
    """The model's Sheet, else its saved run with the command that pushes it. ``short`` is the
    form for Home, whose tables have thirteen columns and show the review state by the value;
    the other form adds each exception of the model."""
    run = dcf.latest(store, ticker)
    marks, look = "", "nw" if short else ""  # the marks of the longer form wrap
    if run and not short:
        review = dcf.review_state(store, run, dt.date.today().isoformat())
        marks = "".join(f" {m.html}" for m in dcf_marks(store, ticker, run, review) if m.tone)
    state = dcf_sheets.sheet_status(store, ticker)
    if sheet := state["sheet_id"]:
        behind = state["status"] == "behind"
        return (
            f"<td class='{look}' data-v='{escape(str(run['observed_on']) if run else '')}'>"
            + _sheet_link(sheet, "Google Sheet")
            + (" <span class='k-pill k-pill-warn'>Sheet behind</span>" if behind else "")
            + f"{marks}</td>"
        )
    if run is None:
        return f"<td class='sub' data-v=''>{'—' if short else 'None yet'}</td>"
    return (
        f"<td class='{look}' data-v='{escape(str(run['observed_on']))}'><a href='/c/{quote(ticker)}#dcf' "
        f"title='Run of {escape(day(run['observed_on']))}'>"
        f"{escape(short_day(run['observed_on']) if short else day(run['observed_on']))}</a> "
        f"{copy_button(_push_command(ticker), 'Copy push' if short else 'Copy kernel dcf push')}{marks}</td>"
    )


def _tier_cell(tier: dcf_tier.Tier) -> str:
    marks = " ".join(m.html for m in tier_marks(tier))
    return f"<td class='nw' data-v='{escape(_TIER_NAMES[tier.state])}'>{marks}</td>"


def library(store: KernelStore, root: Path) -> str:
    """Company by report: the latest of each, linked to the full page."""
    rows: list[str] = []
    for company in tracked(store, root):
        if company.group == "Watchlist":
            continue
        cells, newest = "", _newest_reports(store, company.issuer_id)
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
            + f"<td>{company.group}</td>"
            + _tier_cell(dcf_tier.of(store, company.ticker, company.group))
            + f"{cells}{_model_cell(store, company.ticker)}</tr>"
        )
    heads = (
        "Company",
        "List",
        "DCF tier",
        "Pre-earnings brief",
        "Post-earnings readout",
        "Research brief",
    )
    return _title(
        "Library", "The latest report of each kind, by the quarter it covers. Open one to read it."
    ) + (
        grid([column(h, sort=True) for h in (*heads, "DCF model")], rows, sort=True)
        if rows
        else "<p class='k-empty'>No company on the Portfolio or Evaluation list.</p>"
    )


# --- Home ------------------------------------------------------------------------------------

PIPELINE = {"evaluation": "evals", "watchlist": "watch"}  # a list, and its tab on Home
_PRE, _POST, _BRIEF = prebrief.KIND, loop.KIND, research.KIND


def post_form(action: str, button: str, **fields: str) -> str:
    """A one-button form: a list change the owner makes from a row."""
    hidden = "".join(
        f"<input type='hidden' name='{name.rstrip('_')}' value='{escape(value)}'>"
        for name, value in fields.items()
    )
    return (
        f"<form class='inline' method='post' action='{action}'>{hidden}"
        f"<button class='k-btn k-btn-quiet k-btn-sm'>{escape(button)}</button></form>"
    )


def _add_form(name: str) -> str:
    return (
        "<form class='inline add-row' method='post' action='/l/add'>"
        f"<input type='hidden' name='list' value='{name}'>"
        f"<input type='hidden' name='next' value='/#{PIPELINE[name]}'>"
        "<input name='ticker' placeholder='Ticker' aria-label='Ticker' required>"
        "<input name='note' placeholder='Note' aria-label='Note'>"
        f"<button class='k-btn k-btn-quiet k-btn-sm'>Add to {name.capitalize()}</button></form>"
    )


def _search(name: str, label: str) -> str:
    return (
        f"<input type='search' class='search' data-table-search='{name}' placeholder='{label}' "
        f"aria-label='{label}'>"
    )


def _cell(shown: str, value: object = "", *, num: bool = True, tip: str = "") -> str:
    """A table cell. ``value`` is what it sorts by; an empty one sorts last in both orders."""
    cls = "num" if num else "nw"
    title = f" title='{escape(tip)}'" if tip else ""
    return f"<td class='{cls}' data-v='{escape(str(value))}'{title}>{shown or '—'}</td>"


def _who_cell(company: Company) -> str:
    return (
        f"<td class='co' data-v='{escape(company.ticker)}'>"
        f"<a class='name' href='/c/{quote(company.ticker)}'>{escape(company.ticker)}</a>"
        f"<div class='sub' title='{escape(company.name)}'>{escape(company.name)}</div></td>"
    )


def _thesis_cell(state: Standing) -> str:
    rank = _CASES.index(state.case) if state.case in _CASES else ""
    tip = f"{state.counts()}, quarter ended {day(state.checked)}" if state.checked else ""
    return _cell(pill(state.case), rank, num=False, tip=tip)


def _price_cell(state: Standing, priced: str) -> str:
    if state.price is None:
        return _cell("—")
    seen = str(state.price["observed_on"])
    dated = f"<span class='sub'>{escape(short_day(seen))}</span> " if seen != priced else ""
    value = float(state.price["value"])
    return _cell(dated + escape(money(value, state.currency)), value, tip=f"Close of {day(seen)}")


def _model_cells(state: Standing) -> str:
    """The base value and its gap. A DCF that may not be compared has its badge for a gap."""
    base, gap, mark = state.base, state.gap, review_mark(state.review)
    shown = "—" if gap is None else _signed(gap)
    return _cell(escape(money(base, state.currency)), "" if base is None else base) + _cell(
        mark.html if mark and mark.tone else shown,
        "" if gap is None else round(gap * 100, 2),
        tip=mark.why if mark else "",
    )


def _print_cell(coming: tuple[str, bool] | None) -> str:
    if coming is None:
        return _cell("—", num=False)
    when, estimated = coming
    shown = escape(short_day(when)) + (" <span class='sub'>est.</span>" if estimated else "")
    return _cell(
        shown, when, num=False, tip=f"{day(when)}, {'estimated' if estimated else 'confirmed'}"
    )


def _report_cells(reports: Mapping[str, sqlite3.Row]) -> str:
    out = ""
    for kind in (_PRE, _POST, _BRIEF):
        row = reports.get(kind)
        if row is None:
            out += _cell("—", num=False)
            continue
        end = str(row["period_end"] or "")[:10]
        tip = f"{kind_name(kind)}, quarter ended {day(end)}, saved {day(row['created_at'])}"
        link = f"<a href='/r/{row['id']}'>{escape(month(end) or 'Open')}</a>"
        out += _cell(link, end, num=False, tip=tip)
    return out


def _row(company: Company, cells: str, tags: Iterable[str] = ()) -> str:
    words = f"{company.ticker} {company.name} {company.note}".lower()
    return (
        f"<tr data-href='/c/{quote(company.ticker)}' data-tags='{' '.join(tags)}' "
        f"data-words='{escape(words)}'>{_who_cell(company)}{cells}</tr>"
    )


_REPORT_HEADS = (
    column("Next print", sort=True),
    column("Pre", sort=True, tip="The latest pre-earnings brief, by its quarter"),
    column("Post", sort=True, tip="The latest post-earnings readout, by its quarter"),
    column("Brief", sort=True, tip="The latest research brief, by its quarter"),
    column("DCF", sort=True, tip="The model in Google Sheets, else the run saved here"),
)
_VALUE_HEADS = (
    column("DCF base", num=True, sort=True, tip="Base fair value per share"),
    column(
        "DCF gap", num=True, sort=True, tip="DCF base / price - 1. Below zero, the price is higher"
    ),
)


def _portfolio(
    store: KernelStore, held: Sequence[Company], states: Mapping[str, Standing], priced: str
) -> tuple[str, str]:
    """The summary strip, and the holdings table with its filters."""
    book = portfolio.book(store, dt.date.today().isoformat())
    weights = {t: float(r["value"]) for t, r in book["weights"].items()}
    wanted, sleeve = decisions.targets(store), risk.sleeves(store, book["weights"])
    total = {
        kind: sum(weights[t] for t, k in sleeve.items() if k == kind) * 100
        for kind in ("active", "passive", "cash", "unclassified")
    }
    rows: list[tuple[float, str, str]] = []
    tally = Counter[str]()
    for company in held:
        t, state = company.ticker, states[company.ticker]
        weight, target, pe = weights.get(t), wanted.get(t), forward_pe(store, t)
        tags = [
            name
            for name, on in (
                ("pressure", state.case in PRESSED),
                ("stretched", state.gap is not None and state.gap <= STRETCHED),
                ("brief", _BRIEF in state.reports),
            )
            if on
        ]
        tally.update(tags)
        off = None if weight is None or target is None else weight * 100 - target
        cells = (
            _cell(
                "—" if weight is None else f"{weight * 100:.1f}%", "" if weight is None else weight
            )
            + _cell(
                "—" if off is None else f"{off:+.1f} pp",
                "" if off is None else round(off, 3),
                tip="" if target is None else f"Target {target:.1f}%",
            )
            + _thesis_cell(state)
            + _price_cell(state, priced)
            + _cell(
                f"{pe[0]:.1f}x" if pe else "—",
                pe[0] if pe else "",
                tip=f"As of {day(pe[1])}" if pe else "",
            )
            + _model_cells(state)
            + _print_cell(next_print(store, t))
            + _report_cells(state.reports)
            + _model_cell(store, t, short=True)
        )
        rows.append((-(weight or 0.0), t, _row(company, cells, tags)))
    cases = Counter(states[c.ticker].case for c in held)
    unjudged = sum(n for case, n in cases.items() if case is None)
    pressed = cases["broken"] + cases["pressured"]
    said = f"{cases['broken']} broken · {cases['pressured']} pressured"
    said += f" · {unjudged} not judged" if unjudged else ""
    strip = (
        "<dl class='strip' aria-label='Summary'>"
        + tile(
            "Active Book",
            f"{total['active']:.1f}%" if weights else "—",
            _many(len(held), "holding"),
        )
        + tile(
            "Passive + Cash",
            f"{total['passive'] + total['cash']:.1f}%" if weights else "—",
            f"{total['passive']:.1f}% funds · {total['cash']:.1f}% cash"
            if weights
            else "No weights stored",
        )
        + tile(
            "Thesis Pressure",
            f"{pressed} of {len(held)}" if unjudged < len(held) else "—",
            said if unjudged < len(held) else "No thesis check stored",
            " role='button' tabindex='0' data-filter-trigger='pressure' data-filter-for='portfolio' "
            "aria-pressed='false' title='Show the broken and pressured names only'",
        )
        + "</dl>"
    )
    pills = "".join(
        f"<button type='button' class='k-btn k-btn-quiet k-btn-sm' data-filter='{tag}' "
        f"aria-pressed='{'true' if tag == 'all' else 'false'}'>{label} ({count})</button>"
        for tag, label, count in (
            ("all", "All", len(held)),
            ("pressure", "Broken / Pressured", tally["pressure"]),
            ("stretched", "Stretched vs DCF", tally["stretched"]),
            ("brief", "Has Brief", tally["brief"]),
        )
    )
    notes = [f"Prices as of {day(priced)}." if priced else ""]
    if waiting := [c.ticker for c in held if states[c.ticker].unreviewed]:
        notes.append(f"No DCF gap is shown for {_names(waiting)} until you sign the model off.")
    if weights:
        notes.append(
            f"Weights sum to {sum(weights.values()) * 100:.1f}% of NAV, {day(book['as_of'])}."
        )
        missing = [c.ticker for c in held if c.ticker not in weights]
        notes.append(f"No stored weight for {_names(missing)}." if missing else "")
        loose = [t for t, k in sleeve.items() if k == "unclassified"]
        notes.append(
            f"{total['unclassified']:.1f}% is in names of no known kind ({_names(loose)})."
            if loose
            else ""
        )
    heads = [
        column("Company", sort=True),
        column("Weight", num=True, sort=True, first="descending"),
        column("Target gap", num=True, sort=True, tip="Weight less your target weight"),
        column("Thesis", sort=True),
        column("Price", num=True, sort=True),
        column("Fwd P/E", num=True, sort=True),
        *_VALUE_HEADS,
        *_REPORT_HEADS,
    ]
    return strip, (
        "<section id='portfolio'>"
        + sub_head("Active portfolio")
        + (
            "<div class='filter-bar'><div data-filter-group='portfolio' role='group' "
            f"aria-label='Filter the portfolio'>{pills}</div>{_search('portfolio', 'Filter portfolio')}</div>"
            + grid(heads, [r for *_, r in sorted(rows)], sort=True, cls="dense", name="portfolio")
            if rows
            else "<p class='k-empty'>No holding is stored.</p>"
        )
        + f"<p class='note'>{escape(' '.join(filter(None, notes)))} "
        "<a href='/p'>Weights and posture</a></p></section>"
    )


def _evaluation(
    store: KernelStore, names: Sequence[Company], states: Mapping[str, Standing], priced: str
) -> str:
    rows: list[tuple[float, str, str]] = []
    for company in names:
        t, state, held = company.ticker, states[company.ticker], on_file(store, company)
        fit = store.series(f"{risk.FIT}{t}", latest_only=True)
        rank = -float(fit[-1]["value"]) if fit and fit[-1]["value"] is not None else 0.0
        cells = (
            fit_cell(store, t)
            + _thesis_cell(state)
            + _cell(
                f"{held.quarters}Q rev, {_many(held.calls, 'call')}",
                held.quarters * 1000 + held.calls,
                num=False,
            )
            + _price_cell(state, priced)
            + _model_cells(state)
            + _print_cell(next_print(store, t))
            + _report_cells(state.reports)
            + _model_cell(store, t, short=True)
            + _moves(t, "evaluation")
        )
        rows.append((rank, t, _row(company, cells)))
    heads = [
        column("Company", sort=True),
        column(
            "Fit", num=True, sort=True, first="descending", tip="Fit with the book. 1.00 is neutral"
        ),
        column("Thesis", sort=True),
        column("Coverage", sort=True, tip="Quarters of revenue, and call transcripts"),
        column("Price", num=True, sort=True),
        *_VALUE_HEADS,
        *_REPORT_HEADS,
        "<th class='act'>Actions</th>",
    ]
    return (
        grid(heads, [r for *_, r in sorted(rows)], sort=True, cls="dense", name="pipeline")
        if rows
        else "<p class='k-empty'>The list is empty.</p>"
    ) + _add_form("evaluation")


def _moves(ticker: str, name: str) -> str:
    other = next(n for n in PIPELINE if n != name)
    move = post_form(
        "/l/move", "Move" if name == "evaluation" else "Promote",
        ticker=ticker, from_=name, to=other, next=f"/#{PIPELINE[name]}",
    )  # fmt: skip
    drop = post_form("/l/remove", "Remove", list=name, ticker=ticker, next=f"/#{PIPELINE[name]}")
    return f"<td class='act'>{move} {drop}</td>"


def _watchlist(
    store: KernelStore,
    names: Sequence[Company],
    states: Mapping[str, Standing],
    listed: Mapping[str, Mapping[str, Any]],
    priced: str,
) -> str:
    rows = [
        _row(
            company,
            f"<td>{escape(str(listed[company.ticker]['note'] or '')) or '<span class=sub>No note yet</span>'}</td>"
            + _cell(
                escape(day(listed[company.ticker]["added_at"])),
                str(listed[company.ticker]["added_at"] or "")[:10],
                num=False,
            )
            + _price_cell(states[company.ticker], priced)
            + _moves(company.ticker, "watchlist"),
        )
        for company in names
    ]
    heads = [
        column("Company", sort=True, first="ascending"),
        column("Exploration note", sort=True),
        column("Added", sort=True),
        column("Price", num=True, sort=True),
        "<th class='act'>Actions</th>",
    ]
    return (
        grid(heads, rows, sort=True, cls="dense", name="pipeline")
        if rows
        else "<p class='k-empty'>The list is empty.</p>"
    ) + _add_form("watchlist")


HOME_BAR = (("#portfolio", "Portfolio"), ("#pipeline", "Pipeline"))


def home(store: KernelStore, root: Path, *, notices: str = "", dropped: str = "") -> str:
    """The holdings, then the evaluation list and the watchlist. ``notices`` is what waits for
    the owner; ``dropped`` names what the loop stopped reading."""
    everyone = {c.ticker: c for c in tracked(store, root)}
    lists = {name: {r["ticker"]: r for r in roster.owner_list(store, name)} for name in PIPELINE}
    states = {t: standing(store, c.issuer_id, t) for t, c in everyone.items()}
    held = [c for c in everyone.values() if c.group == "Portfolio"]
    priced = max(
        (str(s.price["observed_on"]) for s in states.values() if s.price is not None), default=""
    )
    evals = [everyone[t] for t in lists["evaluation"]]
    watch = [everyone[t] for t in lists["watchlist"]]
    tabs = "".join(
        f"<button type='button' role='tab' id='tab-{key}' data-tab='{key}' aria-controls='{key}' "
        f"aria-selected='{'true' if key == 'evals' else 'false'}'>{label} ({count})</button>"
        for key, label, count in (
            ("evals", "Evaluation", len(evals)),
            ("watch", "Watchlist", len(watch)),
        )
    )
    strip, table = _portfolio(store, held, states, priced)
    return (
        f"<h1 class='sr'>Home</h1>{strip}{notices}{table}{dropped}"
        + "<section id='pipeline'><div class='sec-head'>"
        f"<div class='tabs' role='tablist' aria-label='Pipeline'>{tabs}</div>"
        + _search("pipeline", "Filter pipeline")
        + "</div><div id='evals' role='tabpanel' data-tab-panel='evals' aria-labelledby='tab-evals'>"
        + _evaluation(store, evals, states, priced)
        + "</div><div id='watch' role='tabpanel' data-tab-panel='watch' aria-labelledby='tab-watch' hidden>"
        + _watchlist(store, watch, states, lists["watchlist"], priced)
        + "</div></section>"
    )


# --- company hub -----------------------------------------------------------------------------

HUB_BAR = (
    ("#reports", "Reports"),
    ("#rules", "Thesis Rules"),
    ("#decisions", "Decisions"),
    ("#red-team", "Red-Team"),
    ("#commitments", "Commitments"),
    ("#segments", "Segments & Peers"),
    ("#tools", "Tools"),
)
THIN_BAR = (
    ("#watch-note", "Exploration Note"),
    ("#promote", "Promote"),
    ("#segments", "Segments & Peers"),
    ("#tools", "Tools"),
)


def company_of(store: KernelStore, ticker: str, root: Path) -> Company | None:
    """The company with this ticker, on a list of the owner or not; None when it is unknown."""
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return None
    named = store.ticker(issuer_id)
    found = next((c for c in tracked(store, root) if c.issuer_id == issuer_id), None)
    return found or Company(issuer_id, named, store.issuer_names().get(issuer_id, ""), "", "")


def context(store: KernelStore, issuer_id: int, ticker: str, here: str) -> str:
    """The topbar's links between a company's pages. ``here`` is ``hub`` or a report kind; a
    report of that kind is marked even when it is an older one, and the link is the latest."""
    newest = _newest_reports(store, issuer_id)

    def marked(name: str) -> str:
        return " aria-current='true'" if name == here else ""

    out = f"<a href='/c/{quote(ticker)}'{marked('hub')}>Hub</a>"
    for kind, label in ((_PRE, "Pre"), (_POST, "Post"), (_BRIEF, "Brief")):
        row = newest.get(kind)
        out += (
            f"<a href='/r/{row['id']}' title='{escape(kind_name(kind))}, {escape(day(row['period_end']))}'"
            f"{marked(kind)}>{label}</a>"
            if row
            else f"<span aria-disabled='true' title='{escape(kind_name(kind))}: not written'>{label}</span>"
        )
    sheet = dcf_sheets.sheet_status(store, ticker)["sheet_id"]
    if sheet:
        out += _sheet_link(sheet, "DCF")
    elif here == "hub":
        out += "<a href='#dcf'>DCF</a>"
    else:
        out += f"<a href='/c/{quote(ticker)}#dcf'>DCF</a>"
    return f"<nav class='ctx' aria-label='Company pages'>{out}</nav>"


@dataclass(frozen=True)
class HubParts:
    """What ``reader`` builds for the hub: the write forms, and the prose with its cites."""

    refused: str  # a newer draft the fact check refused
    owner: thesis.Thesis | None
    moved: Sequence[str]  # rules whose verdict changed, ``key: before → after``
    guard: str
    challenges: Sequence[tuple[sqlite3.Row, Mapping[str, Any]]]
    challenge: Callable[[sqlite3.Row, Mapping[str, Any]], str]  # its attack and answer form
    alerts: int
    commitments: str
    claims: int
    shown_claims: int
    segments: str
    valuation: str
    tools: str


def _slugs(keys: Iterable[str]) -> dict[str, str]:
    """An id for each rule key, the same on every render."""
    out: dict[str, str] = {}
    for key in keys:
        base = re.sub(r"[^a-z0-9]+", "-", key.lower()).strip("-") or "rule"
        slug, n = base, 2
        while slug in out.values():
            slug, n = f"{base}-{n}", n + 1
        out[key] = slug
    return out


_LIMITS = {"lt": "below", "le": "at or below", "gt": "above", "ge": "at or above"}
_SCALES = {"thousands": 1e3, "millions": 1e6, "billions": 1e9}


def _reading(value: object, unit: str | None) -> str:
    """A rule's figure in words of its unit; a rule in millions reads as ``-4.13B``."""
    if not isinstance(value, (int, float)):
        return "—"
    if unit in _PERCENT or unit == "percent_decel":
        return f"{value:,.2f}%"
    return number(value * _SCALES.get(unit or "", 1.0), None) + _measure(unit)


def _limit(rule: thesis.Rule | None, check: sqlite3.Row) -> str:
    """When the rule breaks. The thesis file states it; a rule no longer there has the line its
    stored verdict was judged against."""

    def line(comparator: object, threshold: object, unit: str | None, periods: int = 1) -> str:
        word = _LIMITS.get(str(comparator))
        if word is None or threshold is None:
            return ""
        run = f", {periods} quarters in a row" if periods > 1 else ""
        return f"{word} {_reading(threshold, unit)}{run}"

    def stated(of: thesis.Rule) -> str:
        if of.children:
            parts = [stated(child) for child in of.children]
            return f" {of.op} ".join(parts) if all(parts) else ""
        return line(of.comparator, of.threshold, of.unit, of.consecutive_periods)

    return stated(rule) if rule else line(check["comparator"], check["threshold"], check["unit"])


def rule_name(key: str, rule: thesis.Rule | None) -> str:
    plain = key.removesuffix(thesis.EX_ITEMS_BASIS)
    text = (rule.narrative or rule.kpi_name) if rule else ""
    return text or _capital(plain.replace("_", " "))


class Figure(NamedTuple):
    """What a stored verdict was read from: the rule, or one part of a compound rule."""

    rule: thesis.Rule | None
    status: str
    unit: str | None
    quarters: Sequence[Sequence[Any]]  # (end, type, value, fact id), newest first


class Seen(NamedTuple):
    """One quarter's value of a rule, in the unit it was judged in."""

    quarter: Sequence[Any]
    unit: str | None

    @property
    def text(self) -> str:
        return _reading(self.quarter[2], self.unit)

    @property
    def dated(self) -> str:
        return f"{self.text}, {day(self.quarter[0])}"


_PART_READ = re.compile(r"rounded_value|quarter_\d+_of_\d+")  # not judged, yet with a figure


def _judged_from(check: sqlite3.Row) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(check["citations_json"] or "{}"))


def _figures(
    check: sqlite3.Row, rule: thesis.Rule | None, owner: thesis.Thesis | None
) -> list[Figure] | None:
    """The readings behind a verdict. ``thesis.judge_compound`` stores the quarters of all its
    parts in one flat list, so they are given back to their parts here: the reason names the parts
    in turn, and each part's quarters start at the judged one. None when that cannot be done, as
    after a change of the thesis file: a figure is never shown as another metric's."""
    loaded = _judged_from(check)
    quarters = cast(list[list[Any]], loaded.get("quarters") or [])
    if loaded.get("source") != "compound":
        unit = check["unit"] or (rule.unit if rule and not rule.children else None)
        return [Figure(rule, str(check["status"]), unit, quarters)]
    if not (rule and owner and rule.children and check["thesis_sha256"] == owner.sha256):
        return None
    named = "; ".join(rf"{re.escape(part.rule_id)} (\w+) \((.*)\)" for part in rule.children)
    found = re.fullmatch(f"{rule.op}: {named}", str(check["reason"]), re.S)
    if found is None:
        return None
    runs: list[list[list[Any]]] = []
    for quarter in quarters:
        if runs and quarter[0] < runs[-1][-1][0]:
            runs[-1].append(quarter)
        else:
            runs.append([quarter])
    said_ = list(zip(found.groups()[::2], found.groups()[1::2], strict=True))
    read = [status != "cannot_judge" or bool(_PART_READ.match(why)) for status, why in said_]
    if sum(read) != len(runs):
        return None
    left = iter(runs)
    return [
        Figure(part, status, part.unit, next(left) if has else ())
        for part, (status, _), has in zip(rule.children, said_, read, strict=True)
    ]


def _two_quarters(now: Figure, then: Sequence[Figure]) -> tuple[Seen | None, Seen | None]:
    """The judged quarter and the one before it, of the same rule or part: from the verdict when
    it read both, else from the verdict of the quarter before (``then``)."""
    latest = Seen(now.quarters[0], now.unit) if now.quarters else None
    if len(now.quarters) > 1:
        return latest, Seen(now.quarters[1], now.unit)
    same = next((f for f in then if f.rule == now.rule and f.quarters), None)
    return latest, Seen(same.quarters[0], same.unit) if same else None


def quarter_checked_before(store: KernelStore, issuer_id: int) -> str | None:
    """The judged quarter next to the last judged one; None when that quarter was not judged, for
    an older one is no comparison."""
    periods = store.thesis_periods(issuer_id)
    if not periods:
        return None
    before = loop.quarter_before(periods[0], issuers.period_months(store.ticker(issuer_id)))
    return next((p for p in periods[1:] if facts.same_quarter(p, before)), None)


def _cited(quarters: Iterable[Sequence[Any]], tip: str = "") -> list[str]:
    title = f" title='{escape(tip)}'" if tip else ""
    return [
        f"<a href='/s/f{q[3]}'{title}>{escape(month(q[0]) or str(q[1]))}</a>"
        if len(q) > 3 and q[3]
        else escape(month(q[0]) or str(q[1]))
        for q in quarters
    ]


def _verdict(status: str) -> str:
    if status in PRESSED | {"watch"}:
        return pill(status)
    return f"<span class='k-state'>{escape(_VERDICTS.get(status, status))}</span>"


def _pairs(lines: Iterable[tuple[str, str]]) -> str:
    """Names and values, the values as HTML."""
    return (
        "<dl class='kv'>" + "".join(f"<dt>{escape(k)}</dt><dd>{v}</dd>" for k, v in lines) + "</dl>"
    )


_TOGETHER = {
    "and": "On watch when every part is past its limit",
    "or": "On watch when one part is past its limit",
}


def _seen_cell(values: Sequence[Seen | None], names: Sequence[str]) -> str:
    """A rule's reading. A compound rule has one line for each part, in the order of its limits;
    its parts are different metrics, so the cell sorts last."""
    if names:
        return _cell(
            "<br>".join(
                f"<span title='{escape(name)}'>{escape(value.text) if value else '—'}</span>"
                for name, value in zip(names, values, strict=True)
            )
        )
    value = values[0] if values else None
    return _cell(escape(value.text), value.quarter[2]) if value else _cell("—")


def _seen_lines(latest: Seen | None, old: Seen | None) -> list[tuple[str, str]]:
    return [
        ("Latest", escape(latest.dated) if latest else "No value for this quarter"),
        ("Quarter before", escape(old.dated) if old else "—"),
    ]


def _rules(store: KernelStore, company: Company, state: Standing, parts: HubParts) -> str:
    """The last judged quarter's verdict on each rule; a row opens its full reading."""
    if not state.checked:
        return (
            "<section id='rules'>"
            + sub_head("Thesis rules")
            + "<p class='k-empty'>No thesis rule has been judged yet.</p></section>"
            + parts.guard
        )
    checks = _rule_lines(store, company.issuer_id, state.checked)
    without = next(
        (
            str(r["status"])
            for r in store.thesis_checks(company.issuer_id, state.checked)
            if r["line_key"] == thesis.CASE + thesis.EX_ITEMS_BASIS
        ),
        "",
    )
    prior_end = quarter_checked_before(store, company.issuer_id)
    prior = {
        str(r["line_key"]): r
        for r in (_rule_lines(store, company.issuer_id, prior_end) if prior_end else [])
    }
    slugs = _slugs(str(c["line_key"]) for c in checks)
    names = metric_names(store, company.issuer_id) if checks else {}
    known = parts.owner.rules if parts.owner else {}
    order = list(_VERDICTS)
    rows: list[tuple[int, str, str]] = []
    panels: list[str] = []

    def part_name(part: thesis.Rule, n: int) -> str:
        """The metric of a compound rule's part, and how it is taken (a change, a growth rate)."""
        named = part.kpi_name if part.kpi_name not in ("", part.rule_id) else f"Part {n}"
        how = thesis.spec(
            part, company.ticker, thesis.rule_map(),
            lambda label: store.metric_keys(company.issuer_id, label),
        ).get("note")  # fmt: skip
        return f"{named}, {how}" if how else named

    for check in checks:
        key, status = str(check["line_key"]), str(check["status"])
        rule = known.get(key.removesuffix(thesis.EX_ITEMS_BASIS))
        name, loaded = rule_name(key, rule), _judged_from(check)
        figures = _figures(check, rule, parts.owner)
        then = (_figures(prior[key], rule, parts.owner) if key in prior else None) or []
        read = [(f, *_two_quarters(f, then)) for f in figures or []]
        # a compound rule's parts, each with its name; empty for a rule of one figure
        named = [
            part_name(f.rule, n)
            for n, (f, *_) in enumerate(read, 1)
            if f.rule is not None and f.rule is not rule
        ]
        soft = bool(rule.soft if rule else check["soft"])
        limit = _limit(rule, check)
        chips = (" <span class='k-chip'>soft</span>" if soft else "") + (
            " <span class='k-chip'>excluding one-time items</span>"
            if key.endswith(thesis.EX_ITEMS_BASIS)
            else ""
        )
        if named:
            cited = "<br>".join(
                " ".join(_cited(f.quarters, tip)) or "—"
                for tip, (f, *_) in zip(named, read, strict=True)
            )
        else:
            cited = "<br>".join(_cited(loaded.get("quarters") or []))
        mark, ident = _verdict(status), f"panel-hub-rule-{slugs[key]}"
        rows.append(
            (
                order.index(status) if status in order else len(order),
                key,
                f"<tr id='t-{escape(key)}' data-panel='{ident}'>"
                f"<td data-v='{escape(name)}'><button type='button' class='row say'>{escape(name)}</button>{chips}</td>"
                f"<td class='nw' data-v='{order.index(status) if status in order else ''}'>{mark}</td>"
                + _seen_cell([latest for _, latest, _ in read], named)
                + _seen_cell([old for *_, old in read], named)
                + f"<td>{('Watch only: ' if soft and limit else '') + escape(limit) or 'Not stated'}</td>"
                f"<td class='nw'>{cited or '—'}</td></tr>",
            )
        )
        breaks = ("Watch when" if soft else "Breaks when", escape(limit) or "Not stated")
        reason, note = str(check["reason"] or ""), str(loaded.get("note") or "")
        if named or figures is None:
            how = _TOGETHER.get(rule.op if rule else "", "")
            told = _pairs([breaks, *([("Judged", how)] if how else [])])
            for title, (part, latest, old) in zip(named, read, strict=True):
                told += f"<h3>{escape(title)}</h3>" + _pairs([
                    ("State", _verdict(part.status)),
                    *_seen_lines(latest, old),
                    ("Limit", escape(_limit(part.rule, check)) or "Not stated"),
                    ("Quarters", " ".join(_cited(part.quarters)) or "—"),
                ])  # fmt: skip
            if figures is None:
                told += (
                    "<p>The stored check does not say which figure belongs to which part of the "
                    "rule, so no reading is shown. Check the rule again to show them.</p>"
                    + (f"<h3>Quarters</h3><p>{cited}</p>" if cited else "")
                )
        else:
            (whole, latest, old), *_ = read
            audit = next((q[3] for q in whole.quarters if len(q) > 3 and q[3]), None)
            told = (
                _pairs([
                    *_seen_lines(latest, old),
                    breaks,
                    ("Measured on", escape(rule.kpi_name if rule else "") or "Not stated"),
                    ("Why", plain_text(reason, names) or "—"),
                    *([("Note", plain_text(note, names))] if note else []),
                ])
                + (f"<h3>Quarters</h3><p>{cited}</p>" if cited else "")
                + (
                    f"<p><a class='k-btn k-btn-quiet k-btn-sm' href='/s/f{audit}'>Source audit</a></p>"
                    if audit
                    else ""
                )
            )  # fmt: skip
        panels.append(
            side_panel(
                ident,
                f"Checked in code · quarter ended {day(state.checked)}",
                name,
                f"<p>{mark}{chips}</p>{told}"
                + drawer(
                    "Technical details",
                    "Stored rule",
                    f"<p><code>{escape(key)}</code> judged from <code>{escape(str(loaded.get('source') or 'none'))}</code></p>"
                    + "".join(
                        f"<p><code class='wrap'>{escape(raw)}</code></p>"
                        for raw in (reason, note)
                        if raw
                    ),
                ),
            )
        )
    changed = [
        f"{rule_name(key, known.get(key.removesuffix(thesis.EX_ITEMS_BASIS)))} ({step.replace('cannot_judge', 'not judged')})"
        for key, _, step in (line.partition(": ") for line in parts.moved)
    ]
    heads = [
        column("Rule", sort=True),
        column("State", sort=True, first="ascending"),
        column("Latest", num=True, sort=True),
        column("Quarter before", num=True, sort=True),
        column("Breaks when", sort=True),
        column("Quarters"),
    ]
    return (
        "<section id='rules'>"
        + sub_head("Thesis rules", f"{state.counts()}, quarter ended {day(state.checked)}")
        + f"<p class='note' id='t-{thesis.CASE}'>Overall: {pill(state.case or 'not judged')}"
        + (f", excluding one-time items: {pill(without)}" if without else "")
        + (f". Changed since the quarter before: {escape('; '.join(changed))}." if changed else "")
        + "</p>"
        + (
            grid(heads, [r for *_, r in sorted(rows)], sort=True, cls="text") + "".join(panels)
            if rows
            else ""
        )
        + "</section>"
        + parts.guard
    )


_CALLS_MADE = {
    "needs_why": "<span class='k-pill k-pill-warn'>Needs reason</span>",
    "active": "<span class='k-state'>Recorded</span>",
    "superseded": "<span class='k-state'>Superseded</span>",
    "archived": "<span class='k-state'>Archived</span>",
}


def _decided(store: KernelStore, company: Company) -> str:
    found = store.decisions(issuer_id=company.issuer_id)
    rows: list[str] = []
    panels: list[str] = []
    for row in found:
        ident, call = f"panel-hub-decision-{row['id']}", str(row["action"]).capitalize()
        waits, note = row["status"] == "needs_why", str(row["notes"] or "").strip()
        target, dollars = row["target_weight_pct"], row["size_usd"]
        size = " · ".join(
            filter(
                None,
                (
                    f"{float(target):.1f}% target" if target is not None else "",
                    f"${float(dollars):,.0f}" if dollars is not None else "",
                ),
            )
        )
        # a weight and an amount are not one scale: each kind sorts among its own
        rank = (
            f"target {float(target):.2f}"
            if target is not None
            else f"trade {float(dollars):.2f}"
            if dollars is not None
            else ""
        )
        score = (
            "" if waits or row["clarity_score"] is None else f"{float(row['clarity_score']):.2f}"
        )
        when = str(row["decided_on"])[:10]
        mark = _CALLS_MADE[str(row["status"])]
        rows.append(
            f"<tr data-panel='{ident}'>"
            + _cell(escape(day(when)), when, num=False)
            + f"<td><button type='button' class='row'>{escape(call)}</button></td>"
            + _cell(size or "—", rank)
            + f"<td class='nw'>{mark}</td>{_cell(score or '—', score)}"
            f"<td class='clip'>{escape(note) or '<span class=sub>No reason written</span>'}</td></tr>"
        )
        why = (
            f"<p>No reason is on record.</p><p><a class='k-btn k-btn-primary k-btn-sm' "
            f"href='/triage?t={quote(company.ticker)}#fills'>Write the reason in Triage</a></p>"
            if waits
            else f"<h3>Reason</h3><p class='said'>{escape(note) or 'No reason written.'}</p>"
        )
        panels.append(
            side_panel(
                ident,
                f"Decision · {day(when)}",
                f"{call} {company.ticker}",
                f"<p>{mark}</p><dl class='kv'><dt>Size</dt><dd>{size or '—'}</dd><dt>Clarity</dt>"
                f"<dd>{f'{score} of 1.00' if score else '—'}</dd><dt>From</dt>"
                f"<dd>{escape(str(row['source']).replace('_', ' ').capitalize())}</dd></dl>{why}",
            )
        )
    heads = [
        column("Date", sort=True, first="descending"),
        column("Call", sort=True),
        column("Size", num=True, sort=True, tip="Target weights sort first, then trade amounts"),
        column("State", sort=True),
        column("Clarity", num=True, sort=True, tip="Score of the written reason, 0 to 1"),
        column("Reason", sort=True),
    ]
    return (
        "<section id='decisions'>"
        + sub_head("Decisions")
        + (
            grid(heads, rows, sort=True) + "".join(panels)
            if rows
            else "<p class='k-empty'>No decision is recorded.</p>"
        )
        + "</section>"
    )


_SEVERITIES = {"high": "bad", "medium": "warn", "low": ""}


def severity(detail: Mapping[str, Any]) -> tuple[int | str, str]:
    """A challenge's severity: what it sorts by, and its badge (plain text when it is low)."""
    given = str(detail.get("severity") or "").lower()
    if given not in _SEVERITIES:
        return "", "—"
    tone, label = _SEVERITIES[given], given.capitalize()
    return list(_SEVERITIES).index(given), (
        f"<span class='k-pill k-pill-{tone}'>{label}</span>" if tone else label
    )


def _alert_link(company: Company, count: int) -> str:
    """The alerts stay in Triage, where they are dismissed; the hub only says how many there are."""
    return (
        f"<a href='/triage?t={quote(company.ticker)}#alerts'>"
        f"{_many(count, 'disclosure alert')} &rsaquo;</a>"
    )


def _challenged(company: Company, parts: HubParts) -> str:
    rows: list[tuple[str, str]] = []
    panels: list[str] = []
    for row, detail in parts.challenges:
        rank, mark = severity(detail)
        ident, asked = f"panel-hub-challenge-{row['id']}", str(row["created_at"])[:10]
        lens = str(detail.get("lens") or "").replace("_", " ").capitalize()
        title = str(detail.get("title") or lens or "Challenge")
        question = re.sub(r"\s*\[[fptsd]:[^\]]+\]", "", str(row["body"]))
        rows.append(
            (
                f"{rank if rank != '' else 9}",
                f"<tr data-panel='{ident}'><td data-v='{rank}'>{mark}</td><td>{escape(lens) or '—'}</td>"
                f"<td><button type='button' class='row say'>{escape(title)}</button></td>"
                f"<td>{escape(question)}</td>{_cell(escape(day(asked)), asked, num=False)}</tr>",
            )
        )
        panels.append(
            side_panel(
                ident, f"Red-team challenge · {day(asked)}", title, parts.challenge(row, detail)
            )
        )
    link = f"<span class='end'>{_alert_link(company, parts.alerts)}</span>" if parts.alerts else ""
    heads = [
        column("Severity", sort=True, first="ascending"),
        *(column(h, sort=True) for h in ("Lens", "Challenge", "Question", "Asked")),
    ]
    return (
        f"<section id='red-team'><div class='sec-head'><h2>Red-team challenges</h2>{link}</div>"
        + (
            grid(heads, [r for _, r in sorted(rows, key=lambda r: r[0])], sort=True, cls="text")
            + "".join(panels)
            if rows
            else "<p class='k-empty'>No challenge is open.</p>"
        )
        + "</section>"
    )


def _quarter_columns(
    store: KernelStore, ticker: str, rows: Sequence[sqlite3.Row]
) -> tuple[list[str], str, prebrief.Schedule | None] | None:
    """The last four reported quarter ends, oldest first, the one that prints next, and its
    schedule. None when nothing says which quarter was the last."""
    step, plan = issuers.period_months(ticker), prebrief.schedule(store, ticker)
    known = prebrief.quarters(store, ticker)
    ends = store.fiscal_ends(store.issuer_id(ticker) or 0)
    briefs = [str(r["period_end"])[:10] for r in rows if r["kind"] == _PRE and r["period_end"]]
    if known:
        last = known[0]
    elif ends:
        last = ends[0][0]
    elif briefs:
        last = loop.quarter_before(max(briefs), step)
    else:
        return None
    if plan is not None and prebrief.printed(store, plan):  # in, and its readout is still due
        last, plan = plan.period_end, None
    return (
        [loop.quarter_before(last, step * back) for back in (3, 2, 1, 0)],
        loop.quarter_before(last, -step),
        plan,
    )


def _reports_section(store: KernelStore, company: Company, state: Standing, refused: str) -> str:
    """Four quarters and the next print, each cell the report itself; the brief and the model
    beside them; every other stored report in the drawer below."""
    rows = store.artifact_list(company.issuer_id)
    ends = {
        str(r["period_end"])[:10] for r in rows if r["kind"] in (_PRE, _POST) and r["period_end"]
    }
    found = _quarter_columns(store, company.ticker, rows)
    linked: set[int] = set()

    def written(kind: str, near: Collection[str]) -> sqlite3.Row | None:
        same = [r for r in rows if r["kind"] == kind and str(r["period_end"])[:10] in near]
        newest = max(same, key=lambda r: (str(r["created_at"]), int(r["id"])), default=None)
        if newest is not None:
            linked.add(int(newest["id"]))
        return newest

    def cell(kind: str, label: str, near: Collection[str], missing: str) -> str:
        row = written(kind, near)
        if row is None:
            return f"<td><span class='sub'>{missing}</span></td>"
        return (
            f"<td data-href='/r/{row['id']}'><a class='k-btn k-btn-quiet k-btn-sm' href='/r/{row['id']}'>"
            f"{label}</a><div class='sub'>Saved {escape(short_day(row['created_at']))}</div></td>"
        )

    if found:
        past, coming, plan = found
        # A 52/53-week filer dates one quarter 10-31 in a release and 11-01 in the filing.
        near = {
            end: next(group for group in facts.quarters([*ends, end]) if end in group)
            for end in (*past, coming)
        }
        heads = ""
        for end in past:
            actual = sorted(set(near[end]) & ends) or [end]
            heads += (
                f"<th scope='col'>{escape(month(end))}<div class='sub'>Ended "
                f"{escape(' / '.join(short_day(e) for e in actual))}</div></th>"
            )
        when = (
            f"{short_day(plan.expected_print)}"
            + ("" if plan.year_ago_accepted == "issuer_calendar" else " est.")
            if plan
            else "Date unknown"
        )
        table = (
            "<table class='q4'><thead><tr><th scope='col'>Report</th>"
            f"{heads}<th scope='col'>Next print: {escape(month(coming))}<div class='sub'>{escape(when)}</div></th>"
            "</tr></thead><tbody><tr><th scope='row'>Pre-print</th>"
            + "".join(cell(_PRE, "Pre-brief", near[end], "Not written") for end in (*past, coming))
            + "</tr><tr><th scope='row'>Post-print</th>"
            + "".join(cell(_POST, "Readout", near[end], "Not written") for end in past)
            + cell(_POST, "Readout", near[coming], "Not due yet")
            + "</tr></tbody></table>"
        )
    else:
        words = "No quarter is on file yet."
        if company.group == "Watchlist":
            words = "Promote the name to Evaluation to start its reports."
        table = f"<p class='k-empty pad'>{words}</p>"
    brief = state.reports.get(_BRIEF)
    if brief is not None:
        linked.add(int(brief["id"]))
        written_on = f"{month(brief['period_end'])}, saved {short_day(brief['created_at'])}"
        memo = (
            f"<div class='box hub-card' data-href='/r/{brief['id']}'>"
            f"<a class='k-btn k-btn-primary' href='/r/{brief['id']}'>Research Brief</a>"
            f"<span class='sub'>{escape(written_on.removeprefix(', '))}</span></div>"
        )
    else:
        command = f"python -m kernel research --ticker {company.ticker} --db <live kernel database>"
        memo = (
            "<div class='box hub-card' data-panel='panel-hub-no-brief'>"
            "<button type='button' class='k-btn k-btn-quiet' data-panel='panel-hub-no-brief'>No Brief"
            "</button>"
            "<span class='sub'>Not written. Show the command</span></div>"
            + side_panel(
                "panel-hub-no-brief",
                "Research brief",
                f"{company.ticker} has no brief yet",
                f"<p>Run this on the host to write it:</p><code class='cmd'>{escape(command)}</code>"
                f"<p>{copy_button(command, 'Copy the command')}</p>",
            )
        )
    sheet = dcf_sheets.sheet_status(store, company.ticker)
    marks = (
        "".join(m.html for m in dcf_marks(store, company.ticker, state.run, state.review) if m.tone)
        if state.run
        else ""
    )
    if sheet["sheet_id"]:
        behind = sheet["status"] == "behind"
        model = (
            "<div class='box hub-card' data-href='https://docs.google.com/spreadsheets/d/"
            f"{quote(str(sheet['sheet_id']))}/edit'>"
            + _sheet_link(sheet["sheet_id"], "DCF", "k-btn k-btn-primary")
            + "<span class='sub'>"
            + (
                f"Run of {escape(day(state.run['observed_on']))}"
                if state.run
                else "In Google Sheets"
            )
            + (" <span class='k-pill k-pill-warn'>Sheet behind</span>" if behind else "")
            + f"</span>{marks}</div>"
        )
    elif state.run:
        model = (
            "<div class='box hub-card' data-href='#dcf'><a class='k-btn k-btn-quiet' href='#dcf'>"
            f"DCF · Push</a><span class='sub'>Run of {escape(day(state.run['observed_on']))}, not in "
            f"Google Sheets</span>{marks}{copy_button(_push_command(company.ticker), 'Copy kernel dcf push')}</div>"
        )
    else:
        model = (
            "<div class='box hub-card' data-href='#dcf'><a class='k-btn k-btn-quiet' href='#dcf'>No DCF"
            "</a><span class='sub'>Open the workbench to start one</span></div>"
        )
    others = "".join(
        f"<li><a href='/r/{r['id']}'>{escape(kind_name(r['kind']))} · {escape(day(r['period_end']))}</a> "
        f"<span class='sub'>saved {escape(day(r['created_at']))}</span></li>"
        for r in rows
        if int(r["id"]) not in linked
    )
    return (
        "<section id='reports'><div class='hub-top'>"
        f"<div class='box'>{table}</div><div class='hub-side'>{memo}{model}</div></div>"
        + refused
        + (f"<p class='note'>{escape(company.note)}</p>" if company.note else "")
        + (
            drawer("Supporting data", "Older &amp; other reports", f"<ul>{others}</ul>")
            if others
            else ""
        )
        + "</section>"
    )


_MULTIPLES = (  # stored key, its name, the peer median's key
    ("forward_pe", "Forward P/E", "peer_forward_pe_median"),
    ("trailing_pe", "Trailing P/E", ""),
    ("trailing_pe_percentile", "Trailing P/E, place in its five years", ""),
    ("price_to_sales", "Price / sales", ""),
    ("fcf_yield", "Free cash flow yield", ""),
)


def _multiples(store: KernelStore, ticker: str) -> str:
    """The kernel's stored multiples, each with its day and the peers where a median is stored."""
    prefix = f"valuation:{ticker}:"
    held = {
        str(r["series_key"]).removeprefix(prefix): r
        for r in store.latest_series(ticker, "valuation", prefix)
        if r["value"] is not None
    }

    def shown(row: sqlite3.Row) -> str:
        value = float(row["value"])
        if str(row["series_key"]).endswith("_percentile"):
            return f"{value * 100:.0f}% of months at or below"
        return f"{value * 100:.1f}%" if row["unit"] == "ratio" else f"{value:.1f}x"

    rows = [
        f"<tr data-href='/s/s{row['id']}'><td>{escape(label)}</td>"
        f"<td class='num'><a href='/s/s{row['id']}'>{escape(shown(row))}</a></td>"
        f"<td class='num'>{escape(shown(held[peer])) if peer in held else '—'}</td>"
        f"<td class='nw'>{escape(day(row['observed_on']))}</td></tr>"
        for key, label, peer in _MULTIPLES
        if (row := held.get(key)) is not None
    ]
    heads = [
        column("Multiple"),
        column(ticker, num=True),
        column("Peers", num=True, tip="Peer median"),
        column("As of"),
    ]
    return grid(heads, rows, cls="slim") if rows else ""


def _hub_strip(store: KernelStore, company: Company, state: Standing) -> str:
    ticker, today = company.ticker, dt.date.today().isoformat()
    if state.price is not None:
        price = tile(
            "Price",
            escape(money(float(state.price["value"]), state.currency)),
            escape(day(state.price["observed_on"])),
        )
    else:
        price = tile("Price", "—", "No price stored")
    if company.group == "Portfolio":
        held = portfolio.book(store, today)["weights"].get(ticker)
        target = decisions.targets(store).get(ticker)
        place = tile(
            "Weight",
            f"{float(held['value']) * 100:.1f}%" if held else "—",
            f"Target {target:.1f}%" if target is not None else "No target set",
        )
    else:
        fit = store.series(f"{risk.FIT}{ticker}", latest_only=True)
        scored = fit and fit[-1]["value"] is not None
        place = tile(
            "List",
            company.group or "Not listed",
            f"fit {float(fit[-1]['value']):.2f}" if scored else "",
        )
    gap, pe, mark = state.gap, forward_pe(store, ticker), review_mark(state.review)
    against = f"{_signed(gap)} vs price" if gap is not None else "No price to compare"
    peers = store.series(f"valuation:{ticker}:peer_forward_pe_median", latest_only=True)
    held_ = on_file(store, company)
    return (
        "<dl class='strip six' aria-label='Key figures'>"
        + price
        + place
        + tile(
            "Thesis",
            pill(state.case) if state.case else "—",
            escape(month(state.checked)) if state.checked else "Not judged",
        )
        + (
            tile(
                "DCF base & gap",
                escape(money(state.base, state.currency)),
                mark.html if mark and mark.tone else against,
            )
            if state.run
            else tile("DCF base & gap", "—", "No DCF")
        )
        + tile(
            "Forward P/E",
            f"{pe[0]:.1f}x" if pe else "—",
            f"Peers {float(peers[-1]['value']):.1f}x"
            if peers and peers[-1]["value"] is not None
            else "No peer median",
        )
        + tile(
            "Stored evidence",
            f"{held_.quarters}Q rev",
            _many(held_.calls, "call"),
        )
        + "</dl>"
    )


def _tail(parts: HubParts, store: KernelStore, ticker: str) -> str:
    """Segments beside valuation, then the write tools: the end of both kinds of hub."""
    return (
        "<section id='segments'><div class='two'><section id='segment-history'>"
        + sub_head("Segment history")
        + f"{parts.segments}</section><section>"
        + sub_head("Valuation & peers", "Third-party prices and consensus")
        + _multiples(store, ticker)
        + f"<div class='box pad add-row'>{parts.valuation}</div></section></div></section>"
        + "<section id='tools'>"
        + sub_head("Company tools & archive")
        + parts.tools
        + "</section>"
    )


def company_hub(
    store: KernelStore, company: Company, parts: HubParts
) -> tuple[str, Sequence[tuple[str, str]]]:
    """The company page and its section bar. A watched name with nothing on file but its note
    gets a short page."""
    state = standing(store, company.issuer_id, company.ticker)
    head = f"<h1 class='sr'>{escape(company.title)}</h1>" + _hub_strip(store, company, state)
    rules = bool(state.checked or (parts.owner and parts.owner.rules))
    told = rules or parts.challenges or parts.claims or parts.refused
    if (
        company.group == "Watchlist"
        and not told
        and not store.artifact_list(company.issuer_id)
        and not store.decisions(issuer_id=company.issuer_id)
    ):
        promote = post_form(
            "/l/move", "Promote to Evaluation",
            ticker=company.ticker, from_="watchlist", to="evaluation",
            next=f"/c/{quote(company.ticker)}",
        ).replace("k-btn-quiet k-btn-sm", "k-btn-primary")  # fmt: skip
        note = escape(company.note) or "<span class='sub'>No note is saved.</span>"
        link = f"<p class='note'>{_alert_link(company, parts.alerts)}</p>" if parts.alerts else ""
        return (
            head
            + "<div class='two'><section id='watch-note'>"
            + sub_head("Exploration note")
            + f"<div class='box pad'><p>{note}</p></div>{link}</section><section id='promote'>"
            + sub_head("Promote")
            + "<div class='box pad'><p>Evaluation starts the downloads, checks and reports.</p>"
            + f"{promote}</div></section></div>"
            + _tail(parts, store, company.ticker)
        ), THIN_BAR
    count = f"Management commitments ({parts.claims}) on file, {parts.shown_claims} shown"
    return (
        head
        + _reports_section(store, company, state, parts.refused)
        + _rules(store, company, state, parts)
        + _decided(store, company)
        + _challenged(company, parts)
        + "<section id='commitments'>"
        + sub_head("Material commitments", count if parts.claims else "")
        + parts.commitments
        + "</section>"
        + _tail(parts, store, company.ticker)
    ), HUB_BAR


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
    unpriced: dict[str, str] = {}
    failed: list[tuple[str, DcfMark]] = []
    unproven: list[tuple[str, DcfMark]] = []
    today = dt.date.today().isoformat()
    for c in covered:
        if run := dcf.latest(store, c.ticker):
            review = dcf.review_state(store, run, today)
            if review.state == "cannot_judge":
                unpriced[c.ticker] = review.why
            if (graded := _grade_mark(store, c.ticker)).tone:
                (unproven if graded.label == UNPROVEN else failed).append((c.ticker, graded))
        state = dcf_sheets.sheet_status(store, c.ticker)
        if state["status"] in {"pending_push", "behind"}:
            unlinked.append(c.ticker)
        elif state["latest_run"] is None and dcf_tier.of(store, c.ticker, c.group).tier != "none":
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
    if unpriced:
        out.append(
            Issue(
                MODEL,
                f"{_many(len(unpriced), 'DCF model has', 'DCF models have')} no usable price to judge",
                _names(unpriced),
                "No current price in the currency of the value is stored to test it against.",
                "The value still counts, with a warning beside it.",
                "Nothing now. An agent can store the price.",
                [f"{t}: {why}" for t, why in unpriced.items()],
            )
        )
    if failed:
        out.append(
            Issue(
                MODEL,
                f"{_many(len(failed), 'DCF workbook', 'DCF workbooks')} did not pass the "
                "independent check",
                _names(t for t, _ in failed),
                "A second AI model read the workbook and found faults, or could not finish.",
                "The DCF value still shows. The faults can change how much you trust it.",
                "Open the company page and read the grade under DCF.",
                [f"{t}: {mark.why}" for t, mark in failed],
            )
        )
    if unproven:
        out.append(
            Issue(
                MODEL,
                f"{_many(len(unproven), 'DCF workbook', 'DCF workbooks')} passed a check that may "
                "not be independent",
                _names(t for t, _ in unproven),
                "The author of the assumptions is not recorded, so the AI model that checked them "
                "can be the one that wrote them.",
                "The DCF value and its grade still show, with a warning beside the grade.",
                "Nothing now. A new assumption pass records its author.",
                [f"{t}: {mark.why}" for t, mark in unproven],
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


def _owner_issues(
    store: KernelStore, companies: Sequence[Company], waiting: Mapping[str, int]
) -> list[Issue]:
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
    today = dt.date.today().isoformat()
    names = [c.ticker for c in companies if c.group != "Watchlist"]
    if unsigned := risk.dcf_flags(store, names, today)["unreviewed"]:
        out.append(
            Issue(
                OWNER,
                f"{_many(len(unsigned), 'DCF model waits', 'DCF models wait')} for your sign-off",
                _names(unsigned),
                f"The value is more than {dcf.REVIEW_GAP:.0%} from the price, and you have not said "
                "that it stands.",
                "Yes. The value is left out of Risk and of every comparison with the price.",
                "Open the company page. Correct the model, or ask in chat to sign it off with "
                "your reason.",
                [f"python -m kernel dcf signoff --ticker {t} --reason <why>" for t in unsigned],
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
        *_owner_issues(store, companies, waiting),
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
        "Task counterread_loop · run_kernel_loop.bat · 60 minute limit",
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
            (
                "Cost",
                "uses your subscriptions. The Windows task, while it is switched on, pays for the "
                "candidate's calls instead, up to $25 a run.",
            ),
        ),
        "Windows task counterread_eval (run_kernel_eval.bat, 3.5 hour limit) does the same work: "
        "only one of the two should be switched on",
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
            (
                "DCF check and sign-off",
                "has a second AI model grade a workbook, and records your reason when a value far "
                "from the price stands.",
            ),
            (
                "DCF list and Sheets",
                "lists every model with its Google Sheet, brings the Sheets up to date after a "
                "preview, and records the kind of model you want for a company.",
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
            "python -m kernel dcf check|signoff",
            "python -m kernel dcf index|push-all|link|set-tier",
            "python -m kernel eval dcf",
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
REGISTRY = Path(__file__).with_name("schedule") / "registry.json"
RUNNERS = {
    "windows_task_scheduler": "Windows Task Scheduler",
    "antigravity_automation": "Antigravity automation",
    "launchd": "launchd on the Mac",
    "cron": "cron",
}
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
    dcf_judge.JOB: "DCF workbook grade",
}
_COMPANY_STEPS = {  # jobs with one name for each company, ``<job>:<ticker>``
    "dcf_sheet": "Google Sheet sync",
    "dcf_signoff": "DCF sign-off",
    dcf_tier.JOB: "DCF tier choice",
}
_FINE = "Completed"
_FELL_BACK = "Completed (fallback model)"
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
    "quota": "Queued (quota)",
    "queued": "Queued (Antigravity unavailable)",
    "running": "Running",
    "skipped": "Skipped",
}
_FAILED = {  # what ``failed`` means for a job where it is not a step that stopped
    "llm_call": "No answer",
    "decision_clarity_eval": "Below the bar",
    dcf_judge.JOB: "On hold",
}


def step_name(job: str) -> str:
    head = job.partition(":")[0]
    return _STEPS.get(head) or _COMPANY_STEPS.get(head) or head.replace("_", " ").capitalize()


def plain_status(row: Mapping[str, Any] | sqlite3.Row, job: str = "") -> str:
    """A run's status in plain words; a status this page does not know did not finish. A pass
    whose AI calls met the subscription limit is queued, whatever status it ended in. The cause
    is in ``reason_code`` (an AI call's own row) or in the detail."""
    status, text = str(row["status"]), str(row["detail_json"] or "{}")
    if _STATUSES.get(status) == _FINE:  # a call's fallback_from, or a grade's judge_fallback_from
        return _FELL_BACK if 'fallback_from": "' in text else _FINE
    loaded: object = json.loads(text)
    detail = cast(dict[str, object], loaded) if isinstance(loaded, dict) else {}
    reason = str(detail.get("reason") or "")
    code = str(row["reason_code"] or "") if "reason_code" in row.keys() else ""  # noqa: SIM118
    if code.startswith("quota") or reason.startswith("quota") or "LLMError: quota" in text:
        return _STATUSES["quota"]
    if status == "failed" and job in _FAILED:
        return _FAILED[job]
    return _STATUSES.get(status) or _STATUSES.get(reason, "Did not finish")


def _status_html(said_: str) -> str:
    quiet = {_FINE, _FELL_BACK, "Running", "Skipped", _STATUSES["quota"], _STATUSES["queued"]}
    if said_ in quiet:  # nothing for the owner to do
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


def side_panel(ident: str, kicker: str, title: str, body: str) -> str:
    """Side-panel content, inert until its row is pressed."""
    return (
        f"<template id='{ident}' data-kicker='{escape(kicker)}' data-title='{escape(title)}'>"
        f"{body}</template>"
    )


@functools.cache
def _registry() -> dict[str, dict[str, Any]]:
    """The scheduled tasks as ``schedule/registry.json`` states them, by name."""
    loaded = cast(dict[str, Any], json.loads(REGISTRY.read_text(encoding="utf-8")))
    return cast(dict[str, dict[str, Any]], loaded["tasks"])


def _runner(task: Automation) -> tuple[str, str]:
    """What starts the task, in words, and its line of technical details."""
    spec = _registry().get(task.task)
    if spec is None:
        return "A Windows service", task.technical
    name = RUNNERS[str(spec["runner"])]
    sidecar = f" ({spec['sidecar_id']})" if spec.get("sidecar_id") else ""
    return name, f"{name}{sidecar} · {spec['cron']} · {spec['entrypoint']} · {task.technical}"


def _automations(store: KernelStore) -> str:
    rows: list[str] = []
    panels: list[str] = []
    for task in AUTOMATIONS:
        ident = f"panel-{task.task}"
        runner, technical = _runner(task)
        rows.append(
            f"<tr data-panel='{ident}'><td><button type='button' class='row'>{escape(task.title)}"
            f"</button><div class='sub'>{escape(task.task)}</div></td><td>{escape(task.often)}"
            f"<div class='sub'>{escape(runner)}</div></td>"
            f"<td>{_last_result(store, task)}</td><td class='sub'>{escape(task.summary)}</td></tr>"
        )
        steps = "".join(f"<li><b>{escape(a)}:</b> {escape(b)}</li>" for a, b in task.steps)
        panels.append(
            side_panel(
                ident,
                f"Scheduled automation · {task.often}",
                task.title,
                f"<p>{escape(task.summary)}</p><h3>What is included</h3>"
                f"<ul class='check-list'>{steps}</ul>"
                f"<h3>Why runs are not scheduled tasks</h3><p>{escape(_WHY_RUNS)}</p>"
                + drawer("Technical details", "Task and command", f"<p>{escape(technical)}</p>"),
            )
        )
    return (
        sub_head(
            f"Scheduled Automations ({len(AUTOMATIONS)})",
            "The timers on the host. Press one to see what it does.",
        )
        + grid(
            [column(h) for h in ("Automation", "How often", "Last result", "What it does")], rows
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
            side_panel(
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
        sub_head(
            f"Chat-only & On-demand Tools ({len(CHAT_TOOLS)})",
            "These never run on a timer. Ask for one in chat; press one to see what it does.",
        )
        + grid([column(h) for h in ("Tool", "What it saves", "What it does")], rows)
        + "".join(panels)
    )


def _run_log(store: KernelStore, companies: Sequence[Company]) -> str:
    since = (dt.datetime.now(dt.UTC) - dt.timedelta(days=RUN_DAYS)).isoformat(timespec="seconds")
    found = [
        (job, row)
        for job in (*_STEPS, *(f"{job}:{c.ticker}" for job in _COMPANY_STEPS for c in companies))
        for row in store.runs(job, since=since)
    ]
    note = "Steps inside the automations above, not separate tasks"
    head = sub_head(f"Recent Step & Call Logs ({RUN_DAYS} days)", note)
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
        "<p><b>Queued (quota):</b> the AI subscription limit was reached; the next pass tries again. "
        "You do not need to do anything. <b>Queued (Antigravity unavailable):</b> a test waits "
        "because Antigravity is signed out or not installed. <b>Completed (fallback model):</b> the "
        "Claude plan does not include the model asked for, so Sonnet answered. <b>Sent back for rewrite:</b> a draft did not pass the fact check. <b>Partial pass:</b> "
        "some items finished and some wait for the next pass. <b>Did not finish:</b> the step "
        "stopped, and the next pass tries it again. <b>No answer:</b> an AI call failed for a cause "
        "other than the subscription limit. <b>Below the bar:</b> a test ran and some cases did not "
        "pass. <b>On hold:</b> a workbook could not be graded.</p>"
    )
    return (
        head
        + grid(
            [column("Step"), column("Status"), column("Count", num=True), column("Last seen")], rows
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
        panels.append(side_panel(ident, issue.bucket, issue.title, body))
    listed = "".join(f"<li>{escape(line)}</li>" for line in closed)
    return (
        _title(
            "Trust",
            "What is wrong, what a source does not give, what waits for you, and what runs.",
        )
        + f"<dl class='strip'>{cells}<div><dt>Resolved</dt><dd>{len(closed)}</dd>"
        f"<dd class='sub'>Closed in the last {RESOLVED_DAYS} days</dd></div></dl>"
        + sub_head(f"Open issues ({len(found)})", "Press one to see what it means and what to do.")
        + (
            grid([column(h) for h in ("Kind", "Issue", "What to do")], rows) + "".join(panels)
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
