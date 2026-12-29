"""Which stored filing passages answer which research question, whatever forms an issuer files.

``FORM_SECTIONS`` is the one table of item numbers, shared by ``research`` and ``sweep``. The
annual report of a US filer is a 10-K; of a foreign private issuer, a 20-F, whose Item 1 is
"Identity of Directors" and not the business; of a Canadian issuer, a 40-F, whose text sits in
its EX-99 exhibits (the Annual Information Form and the annual MD&A). Foreign and Canadian
issuers report quarters on a 6-K. An issuer outside SEC has only its own releases and slides.
A recent IPO has filed no annual report yet: its prospectus answers the annual questions until
the first one (:func:`recent_ipo` is the whole rule).
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from kernel.store import KernelStore

Regime = Literal["10-K/10-Q", "20-F/6-K", "40-F/6-K", "ir_only"]
Place = tuple[str, str]  # (part, item)

ANNUAL, QUARTERLY = "sec_annual_report", "sec_quarterly_report"
EXHIBIT, EARNINGS = "sec_annual_exhibit", "sec_earnings_filing"
RELEASE, DECK = "ir_press_release", "ir_presentation"
PROSPECTUS = "sec_prospectus"
OTHER_FILING = "sec_filing_other"  # an 8-K or 6-K that reports no quarter
LATER_FILINGS, LATER_PASSAGES = 6, 4  # announcements read after the quarter, passages of each
_ITEM_8K = re.compile(r"(?i)\bItem\s+\d\.\d{2}\b")
# An IPO registers on S-1 (US) or F-1 (foreign) and closes with a 424B4 or 424B1. The first annual
# report is due within 15 months of listing: a fiscal year and 90 days.
ANNUAL_FORMS = ("10-K", "20-F", "40-F")
IPO_REGISTRATIONS = ("S-1", "S-1/A", "F-1", "F-1/A")
IPO_PROSPECTUSES = ("424B4", "424B1")
IPO_WINDOW_DAYS = 456
SOURCE_KINDS = (ANNUAL, QUARTERLY, EXHIBIT, EARNINGS, RELEASE, DECK, PROSPECTUS)

FORM_SECTIONS = {  # (form layout, part, item) -> evidence slot
    ("10-K", "I", "1"): "business",
    ("10-K", "I", "1A"): "risk_factors",
    ("10-K", "II", "7"): "annual_mdna",
    ("20-F", "I", "4"): "business",
    ("20-F", "I", "3"): "risk_factors",
    ("20-F", "I", "5"): "annual_mdna",
    ("10-Q", "I", "2"): "quarter_mdna",
    ("10-Q", "II", "1A"): "quarter_risk_factors",
}
_SWEPT = {
    "risk_factors": "risk factors",
    "annual_mdna": "MD&A",
    "quarter_mdna": "MD&A",
    "quarter_risk_factors": "risk factors",
}
SWEEP_SECTIONS = {place: _SWEPT[slot] for place, slot in FORM_SECTIONS.items() if slot in _SWEPT}
LIMITS = {  # passages kept per slot
    "business": 10,
    "risk_factors": 12,
    "annual_mdna": 10,
    "quarter_mdna": 10,
    "quarter_risk_factors": 4,
}
ANNUAL_SLOTS = ("business", "risk_factors", "annual_mdna")
# A prospectus has no item numbers, and its sections open with long general text.
PROSPECTUS_LIMITS = {"business": 24, "risk_factors": 24, "annual_mdna": 16}
# What each 40-F exhibit can fill: its own slot first, then risks the other one lacks.
EXHIBIT_SLOTS = {
    "business": ("business", "risk_factors"),
    "annual_mdna": ("annual_mdna", "risk_factors"),
}
OPENING = 3000  # characters of an exhibit read for its title

_TEN_K: set[Place] = {("I", "1A"), ("II", "7")}
_AIF, _MDNA = "annual information", r"management.{0,8}s discussion|md\s?&(?:amp;)?\s?a"
_SKIP = r"consent|certif|auditor|qualified person|\b(?:302|906)\b"
_STATEMENTS = r"financial\s*(?:statements|reporting)"
_SKIPPED = re.compile(f"(?i){_SKIP}")
STATEMENTS = re.compile(f"(?i){_STATEMENTS}")
_NAME = re.compile(f"(?i)(?P<business>{_AIF}|aif)|(?P<annual_mdna>{_MDNA}|mda)")
_TITLE = re.compile(
    f"(?i)(?P<skip>{_SKIP}|{_STATEMENTS})|(?P<business>{_AIF})|(?P<annual_mdna>{_MDNA})"
)
_SMALL_CAPS = re.compile(r"(?<!\S)([A-Z]) (?=[A-Z]{2})")  # "M ANAGEMENT", split by tags
_NOT_REPORT = re.compile(f"(?i){_SKIP}|mining|mine safety")
_BOILERPLATE = re.compile(
    r"(?i)forward-looking|safe harbou?r|check mark|securities exchange act|commission file|"
    r"undersigned|disclosure controls|incorporated by reference|principal executive offices"
)
_CONTENTS = re.compile(r"\.{4,}|(?:\. ){4,}")  # dot leaders
_SENTENCE_END = re.compile(r"[a-z)%][.!?](?:\s|$)")
_FORM = re.compile(r"(?i)(?:(10).?k|(20|40).?f)(?![a-z0-9])")
_RISKS_20F = re.compile(r"(?i)risk factor|3\.d")  # Item 3, part D
_PAGE = re.compile(r"(?:^|\s|\.\.)\d{1,3}(?=\s+[^a-z\s])")  # a contents entry's page number
# The words before a title that a sentence refers to ("under the heading Risk Factors").
_REFERENCE = re.compile(
    r"(?i)\b(?:see|under|headings?|sections?|captions?|(?:en)?titled|the|our|in|to|of)\s+$"
)


def _heading(*titles: str) -> re.Pattern[str]:
    """A section title in title case or capitals, not one quoted in a cross-reference or
    listed with its page in the contents."""
    forms = "|".join(re.escape(form) for t in titles for form in (t, t.upper()))
    ends = r"(?![\"”]|\s?[\N{EN DASH}—]|[\s.]*\d)"
    return re.compile(rf"(?<![\"“])(?:{forms}){ends}")


_HEADINGS = {
    "business": _heading(
        "General Development of the Business",
        "Description of the Business",
        "Business of the Company",
        "Business Overview",
        "Business overview",
    ),
    "risk_factors": _heading("Risk Factors", "Risks and Uncertainties"),
}

# A prospectus section starts a page: its title follows a page number or the "Table of Contents"
# link, and text follows it. A contents entry has dots or a page number after it instead, and a
# mention sits inside a sentence.
_PROSPECTUS_TITLES = {
    slot: re.compile(rf"(?:\bTable of Contents|\b\d{{1,3}})\s+(?:{title})\s+[\"\u201c]?[A-Z]")
    for slot, title in {
        "business": r"(?:BUSINESS|Business)(?!\s+(?i:combination|day))",
        "risk_factors": r"(?:RISK FACTORS|Risk Factors)(?!\s+(?i:summary))",
        "annual_mdna": r"(?:MANAGEMENT|Management)(?i:.s discussion and analysis of financial "
        r"condition and results o\s?f operations)",
    }.items()
}


@dataclass
class RoutedFiling:
    regime: Regime
    annual_form: str | None = None  # 10-K | 20-F | 40-F
    sources: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    sections: dict[str, list[dict[str, str]]] = field(
        default_factory=dict[str, list[dict[str, str]]]
    )
    gaps: list[str] = field(default_factory=list[str])

    @property
    def period_end(self) -> str | None:
        """The newest quarter end among the sources."""
        return max((_end(source) for source in self.sources), default="") or None

    def add(self, doc: sqlite3.Row) -> None:
        self.sources.append({k: doc[k] for k in ("id", "kind", "period_end", "filed_at", "url")})

    def keep(self, slot: str, rows: Sequence[sqlite3.Row], limits: Mapping[str, int]) -> None:
        if kept := rows[: limits.get(slot, 0)]:
            self.sections[slot] = [{"cite": f"[p:{r['id']}]", "text": r["text"]} for r in kept]


def _end(doc: sqlite3.Row | Mapping[str, Any]) -> str:
    return str(doc["period_end"] or "")[:10]


def _file(doc: sqlite3.Row) -> str:
    return str(doc["url"] or "").rsplit("/", 1)[-1].lower()


def _locator(row: sqlite3.Row) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(row["locator_json"] or "{}"))


def _place(row: sqlite3.Row) -> Place:
    locator = _locator(row)
    return str(locator.get("part") or "-"), str(locator.get("item") or "")


def _places(rows: Sequence[sqlite3.Row]) -> set[Place]:
    return {place for row in rows if (place := _place(row))[1] not in ("", "cover")}


def form_layout(places: set[Place], kind: str) -> str:
    """The form whose item numbers a filing uses; an annual report with no Item 1A or 7 is
    laid out as a 20-F."""
    if kind == QUARTERLY:
        return "10-Q"
    return "10-K" if places & _TEN_K else "20-F"


def exhibit_role(name: str, opening: str) -> str | None:
    """The slot a 40-F exhibit answers, from its description or file name, else from the title
    it opens with: ``business`` (Annual Information Form), ``annual_mdna``, or None. A consent
    names the AIF and financial statements the MD&A, so whichever title comes first decides."""
    if _SKIPPED.search(name):
        return None
    found = _NAME.search(name) or _TITLE.search(_SMALL_CAPS.sub(r"\1", opening[:OPENING]))
    return found.lastgroup if found and found.lastgroup != "skip" else None


def not_a_report(name: str) -> bool:
    """An exhibit whose description or file name marks a consent, certificate or mine notice."""
    return exhibit_role(name, "") is None and _NOT_REPORT.search(name) is not None


def _annual_form(
    docs: Sequence[sqlite3.Row], annual: sqlite3.Row, rows: Sequence[sqlite3.Row]
) -> str | None:
    """The form an annual report shows it is: by its items, its exhibits, its cover or its file
    name. An issuer that changed forms still has the old one on file."""
    places = _places(rows)
    if places & _TEN_K or ("I", "5") in places:
        return form_layout(places, ANNUAL)
    if any(d["kind"] == EXHIBIT and _end(d) == _end(annual) for d in docs):
        return "40-F"
    cover = " ".join(str(r["text"]) for r in rows[:3] if _place(r)[1] in ("", "cover"))
    named = _FORM.search(cover) or _FORM.search(_file(annual))
    return ("10-K" if named[1] else f"{named[2]}-F") if named else None


def regime_for(store: KernelStore, issuer_id: int, docs: Sequence[sqlite3.Row]) -> Regime:
    """The forms the issuer files. A 20-F or 40-F that no 10-Q follows decides; then SEC's index
    as ``acquire`` stored it, else what the documents (newest first) show."""
    kinds = {str(d["kind"]) for d in docs}
    annual = next((d for d in docs if d["kind"] == ANNUAL), None)
    rows = store.passages(document_id=int(annual["id"])) if annual is not None else []
    form = _annual_form(docs, annual, rows) if annual is not None else None
    since = _end(annual) if annual is not None else ""
    followed = any(d["kind"] == QUARTERLY and _end(d) > since for d in docs)
    if form in ("20-F", "40-F") and not followed:
        return cast(Regime, f"{form}/6-K")
    stored = store.filing_regime(issuer_id)
    if stored in ("10-K/10-Q", "20-F/6-K", "40-F/6-K"):
        return cast(Regime, stored)
    if QUARTERLY in kinds or form == "10-K":
        return "10-K/10-Q"
    places = _places(rows)
    if ("I", "4") in places:
        return "20-F/6-K"
    if EXHIBIT in kinds or (rows and not places and EARNINGS in kinds):  # a cover alone
        return "40-F/6-K"
    return "ir_only" if annual is None and kinds & {RELEASE, DECK} else "10-K/10-Q"


def _prose(text: str) -> bool:
    """Sentences, not a flattened table, a heading or a table of contents."""
    words = text.split()
    figures = sum(any(c.isdigit() for c in word) for word in words)
    return (
        len(words) >= 25
        and figures <= 0.3 * len(words)
        and 80 * len(_SENTENCE_END.findall(text)) >= len(words)
        and not _CONTENTS.search(text)
    )


def _narrative(rows: Sequence[sqlite3.Row]) -> list[sqlite3.Row]:
    """The prose of an unsectioned document without legal boilerplate, or the nearest to it
    that the document has."""
    text = [r for r in rows if r["kind"] not in ("table", "deck_note")]
    prose = [r for r in text if _prose(str(r["text"]))]
    plain = [r for r in prose if len(_BOILERPLATE.findall(str(r["text"]))) < 2]
    return plain or prose or text


def _section(rows: list[sqlite3.Row], slot: str) -> list[sqlite3.Row]:
    """``rows`` from the slot's own heading on; none without it. Read before boilerplate is left
    out, as the two can share a passage. A title followed by a page number or by more titles is
    a contents entry, and one inside a sentence is a cross-reference."""
    texts = [_SMALL_CAPS.sub(r"\1", str(row["text"])) for row in rows]
    for i, text in enumerate(texts):
        for title in _HEADINGS[slot].finditer(text):
            after = " ".join([text[title.end() :], *texts[i + 1 : i + 2]]).split()[:40]
            listed = _PAGE.search(" ".join(after[:12])) is not None
            prose = sum(word[0].islower() for word in after) >= 0.4 * len(after)
            if prose and not listed and not _REFERENCE.search(text[: title.start()]):
                return rows[i:]
    return []


def _route_items(
    out: RoutedFiling, rows: Sequence[sqlite3.Row], form: str, limits: Mapping[str, int]
) -> None:
    held: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        if slot := FORM_SECTIONS.get((form, *_place(row))):
            held.setdefault(slot, []).append(row)
    for slot, found in held.items():
        if (form, slot) == ("20-F", "risk_factors"):  # part D on, or all when none names it
            named = (i for i, row in enumerate(found) if _RISKS_20F.search(str(row["text"])))
            found = found[next(named, 0) :]
        elif (form, slot) == ("20-F", "business"):  # part B on, past the corporate history
            found = _section(found, slot) or found
        out.keep(slot, found, limits)


def _route_40f(
    store: KernelStore,
    out: RoutedFiling,
    cover: Sequence[sqlite3.Row],
    exhibits: Sequence[sqlite3.Row],
    limits: Mapping[str, int],
) -> None:
    """The annual exhibits by what they are, or the 40-F's own text when none is held."""
    by_role: dict[str, tuple[sqlite3.Row, list[sqlite3.Row]]] = {}
    for doc in exhibits:
        rows = store.passages(document_id=int(doc["id"]))
        name = str(doc["source_path"] or "") or _file(doc)  # as the filing index lists it
        role = exhibit_role(name, " ".join(str(r["text"]) for r in rows[:3]))
        if role is not None and rows:
            by_role[role] = (doc, rows)
    for role, slots in EXHIBIT_SLOTS.items():
        if role not in by_role:
            continue
        doc, rows = by_role[role]
        out.add(doc)
        for slot in (s for s in slots if s not in out.sections):
            whole = rows if slot == role else []  # an MD&A exhibit is all MD&A
            found = whole if slot == "annual_mdna" else _section(rows, slot) or whole
            out.keep(slot, _narrative(found), limits)
    if not by_role:
        out.keep("business", _narrative(cover), limits)
        why = "not recognized" if exhibits else "not yet acquired"
        out.gaps.append(f"40-F annual exhibits (AIF/MD&A) {why}; using 40-F cover and 6-K filings")


def recent_ipo(forms: Sequence[str], filed: Sequence[str], today: dt.date) -> int | None:
    """The index of a recent IPO's prospectus among its SEC filings (newest first), or None.

    A recent IPO has no annual report and registered its shares within ``IPO_WINDOW_DAYS``. Its
    newest final prospectus is read, or before pricing its newest draft."""
    if any(form.split("/")[0] in ANNUAL_FORMS for form in forms):
        return None
    since = (today - dt.timedelta(days=IPO_WINDOW_DAYS)).isoformat()
    late = [
        (i, form) for i, (form, day) in enumerate(zip(forms, filed, strict=False)) if day >= since
    ]
    drafts = [i for i, form in late if form in IPO_REGISTRATIONS]
    final = [i for i, form in late if form in IPO_PROSPECTUSES]
    return (final or drafts)[0] if drafts else None


def _route_prospectus(out: RoutedFiling, rows: Sequence[sqlite3.Row]) -> None:
    """The prospectus from each section's own title on, and what no title was found for."""
    for slot, title in _PROSPECTUS_TITLES.items():
        first = next((i for i, row in enumerate(rows) if title.search(str(row["text"]))), None)
        if first is None:
            out.gaps.append(f"prospectus {slot.replace('_', ' ')}: section not located")
        else:
            out.keep(slot, rows[first:], PROSPECTUS_LIMITS)


def _route_latest(
    store: KernelStore,
    out: RoutedFiling,
    docs: Sequence[sqlite3.Row],
    kind: str,
    slot: str,
    limits: Mapping[str, int],
    after: str = "",
) -> None:
    """The narrative of the newest quarter's documents of one kind, an MD&A exhibit first. The
    newest one is a source even without text: it dates the evidence."""
    found = [d for d in docs if d["kind"] == kind and _end(d) > after]
    held = [
        (d, store.passages(document_id=int(d["id"]))) for d in found if _end(d) == _end(found[0])
    ]

    def order(item: tuple[sqlite3.Row, list[sqlite3.Row]]) -> tuple[bool, int]:
        doc, rows = item
        role = exhibit_role(_file(doc), str(rows[0]["text"]) if rows else "")
        return role != "annual_mdna", int(doc["id"])

    held.sort(key=order)
    out.keep(slot, _narrative([row for _, rows in held for row in rows]), limits)
    cited = {entry["cite"] for entry in out.sections.get(slot, [])}
    used = [d for d, rows in held if any(f"[p:{r['id']}]" in cited for r in rows)]
    for doc in used or found[:1]:
        out.add(doc)


def later_announcements(
    store: KernelStore, issuer_id: int, since: str, until: str
) -> list[dict[str, Any]]:
    """What the company announced after the quarter end ``since``, up to ``until``, newest first.
    An 8-K is read from its first numbered item, past the cover page, then its exhibits. A filing
    with no stored text (an ownership form about another company) is passed over."""
    found: dict[str, list[tuple[str, sqlite3.Row]]] = {}  # filing -> its (event date, document)
    for doc in store.documents(issuer_id=issuer_id, kinds=[OTHER_FILING]):
        event_date = str(doc["period_end"] or doc["filed_at"] or "")[:10]
        if since[:10] < event_date <= until[:10]:
            found.setdefault(str(doc["accession"] or doc["id"]), []).append((event_date, doc))
    out: list[dict[str, Any]] = []
    read = 0
    for docs in sorted(found.values(), key=lambda docs: docs[0][0], reverse=True):
        kept: list[dict[str, Any]] = []
        for event_date, doc in sorted(docs, key=lambda item: int(item[1]["id"])):
            rows = store.passages(document_id=int(doc["id"]))
            first = next((i for i, r in enumerate(rows) if _ITEM_8K.search(str(r["text"]))), 0)
            kept += [
                {"cite": f"[p:{r['id']}]", "event_date": event_date, "text": r["text"]}
                for r in rows[first:]
            ]
        out += kept[:LATER_PASSAGES]
        read += bool(kept)
        if read == LATER_FILINGS:
            break
    return out


def route_research(
    store: KernelStore, issuer_id: int, *, limits: Mapping[str, int] = LIMITS
) -> RoutedFiling:
    """The passages a research brief reads, by slot, with their sources and what is missing."""
    docs = store.documents(issuer_id=issuer_id, kinds=SOURCE_KINDS)
    out = RoutedFiling(regime_for(store, issuer_id, docs))
    annual, quarterly = (
        next((d for d in docs if d["kind"] == kind), None) for kind in (ANNUAL, QUARTERLY)
    )
    since = _end(annual) if annual is not None else ""
    if annual is not None:
        rows = store.passages(document_id=int(annual["id"]))
        form = _annual_form(docs, annual, rows) or out.regime.split("/")[0]
        out.annual_form = form
        out.add(annual)
        if form == "40-F":
            exhibits = [d for d in docs if d["kind"] == EXHIBIT and _end(d) == since]
            _route_40f(store, out, rows, exhibits, limits)
        else:
            _route_items(out, rows, form, limits)
        if not out.gaps:
            missing = [s.replace("_", " ") for s in ANNUAL_SLOTS if s not in out.sections]
            out.gaps += [
                f"{form} {name}: section not located in the stored text" for name in missing
            ]
    prospectus = next((d for d in docs if d["kind"] == PROSPECTUS), None)
    if annual is None and prospectus is not None:
        out.add(prospectus)
        _route_prospectus(out, store.passages(document_id=int(prospectus["id"])))
        out.gaps.append("no annual report stored; the IPO prospectus stands in for it")
    if quarterly is not None and (annual is None or _end(quarterly) > since):
        out.add(quarterly)
        _route_items(out, store.passages(document_id=int(quarterly["id"])), "10-Q", limits)
    elif out.regime in ("20-F/6-K", "40-F/6-K"):
        _route_latest(store, out, docs, EARNINGS, "quarter_mdna", limits, since)
    if not out.sources:
        _route_latest(store, out, docs, RELEASE, "quarter_mdna", limits)
        _route_latest(store, out, docs, DECK, "business", limits)
        if out.sources:
            who = "non-SEC issuer" if out.regime == "ir_only" else "no SEC report stored"
            out.gaps.append(f"{who}; using IR release/presentation passages")
    elif annual is None and prospectus is None:
        out.gaps.append("no annual report stored")
    return out
