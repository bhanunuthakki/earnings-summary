"""``dcf_workbook``: one DCF run as the five-tab workbook of ``directives/dcf_valuation.md``.

``build`` lays the tabs out, runs the run's own engine over the input cells (``dcf_cells``) and
saves every formula with its figure. The result is the file and a cell map: each input cell by
section, heading, label, case and year, so an edited workbook can be read back. This module holds
what every model type shares; the rows of a driver model are in ``dcf_tabs_driver`` and those of
every other model in ``dcf_tabs_other``.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import textwrap
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any, cast

from kernel import (
    dcf,
    dcf_changes,
    dcf_drivers,
    dcf_readiness,
    dcf_tabs_driver,
    dcf_tabs_other,
    valuation,
)
from kernel.dcf_book import (
    BLACK,
    BLUE,
    COMPARISON,
    FORECAST,
    GREEN,
    GREY,
    HEADER,
    INPUT,
    PARTIAL,
    SECTION,
    SUBSECTION,
    WHITE,
    Key,
    Layout,
    Look,
    Tab,
    a1,
    formula,
)
from kernel.dcf_cells import X, both, iff, now, recording, same
from kernel.dcf_draft import (
    CASE_COL,
    CASES,
    HISTORY_NOTES,
    VALUATION_NOTES,
    Draft,
    added,
    joined,
    middle,
    text,
)
from kernel.dcf_history import history
from kernel.dcf_reading import links
from kernel.store import KernelStore

LAYOUT_VERSION = 1  # raise it when a label or section an import looks for changes
SELECTOR = ("1 - Bear", "2 - Base", "3 - Bull")
SELECTOR_CELL, CASE_CELL = "B6", "B7"  # of Valuation
RESULT_LABEL = "Value per share (US$)"
BRIDGE = "Steps from the earlier value to this one"
_V, _M = "Valuation", "Model"


@dataclass(frozen=True)
class Built:
    """A workbook and the map back from its cells to the run's inputs."""

    content: bytes
    cell_map: dict[str, Any]


def has_model(engine: str) -> bool:
    """Whether a run of ``engine`` can be worked out again, and so read back from a workbook."""
    return engine in dcf.ENGINES and engine != dcf_tabs_other.LEGACY


def _first_year(d: sqlite3.Row, detail: Mapping[str, Any], store: KernelStore | None) -> dt.date:
    """The end of the first forecast year: stated by the run, else a year after the last
    reported one, else the end of the run's own year."""
    inputs = cast(dict[str, Any], detail["inputs"])
    if stated := inputs.get("fiscal_year_end"):
        return dt.date.fromordinal(int(stated))
    on = dt.date.fromisoformat(str(d["observed_on"])[:10])
    if start := inputs.get("forecast_start_year"):
        return dt.date(int(start), 12, 31)
    found = dcf_readiness.reported(store, d["ticker"], ["revenue"], on.isoformat()) if store else []
    ends = [str(f.period_end)[:10] for f in found if f.period_type == "FY"]
    if not ends:
        return dt.date(on.year, 12, 31)
    last = dt.date.fromisoformat(max(ends))
    return dcf_readiness.year_ends(last)[1]


def build(row: sqlite3.Row, store: KernelStore | None = None, on: str | None = None) -> Built:
    """The workbook of a stored run. Without a store the reported history, the consensus and the
    peers are ``n/a``; nothing is fetched and nothing is written."""
    detail = json.loads(row["detail_json"])
    tabs = dcf_tabs_driver if detail["engine"] in dcf_drivers.ENGINES else dcf_tabs_other
    first = _first_year(row, detail, store)
    started = float(detail["inputs"].get("ytd:quarters") or 0) > 0
    today = on or dt.datetime.now(dt.UTC).date().isoformat()
    d = Draft(row, store, _tabs(row, detail, store, first, started=started), today)
    years = {n: f"FY{end.year}E" for n, end in enumerate(dcf_readiness.year_ends(first), 1)}
    _selector(d)
    tabs.market(d)
    history(d, first)
    tabs.model(d)
    tabs.flows(d, years)
    tabs.values(d)
    tabs.returns(d, years)
    tabs.implied(d)
    tabs.grids(d)
    d.section(_V, "9. Tests and open points")
    tabs.tests(d)
    _shown_test(d)
    held = dcf_readiness.estimates(store, d.ticker, first, today)
    _open_points(d, years, held)
    _outside(d, years, held, first)
    _changes(d)
    _how_to_use(d)
    names = {"Model": "base", "Bear": "bear", "Base": "base", "Bull": "bull"}
    with recording(Layout(d.book, d.slots, names)):
        d.out = tabs.run(d)
        _color_code(d)
        _mark_unused(d)
        _explain_gaps(d)
        content = d.book.save()
    return Built(content, _cell_map(d))


def _cell_map(d: Draft) -> dict[str, Any]:
    """Where each input and the three values are, with the notes beside the inputs: a changed
    note is the owner's reason."""
    tab, number, _ = d.at["value_per_share"]
    rows = {(t.name, r.number): r for t in d.book.tabs.values() for r in t.rows}
    place = {"tab": tab, "section": rows[tab, number].section, "heading": rows[tab, number].heading}
    cells = {c: a1(number, n) for c, n in zip(CASES, (2, 3, 4), strict=True)}
    notes = {(e["tab"], e["row"]): now(rows[e["tab"], e["row"]].note) for e in d.entries}
    return {
        "layout_version": LAYOUT_VERSION,
        "entries": d.entries,
        "notes": {f"{t}!{n}": str(words) for (t, n), words in notes.items() if words},
        "results": {**place, "label": RESULT_LABEL, "cells": cells},
    }


def write(row: sqlite3.Row, path: Path, store: KernelStore | None = None) -> dict[str, Any]:
    """Save the workbook of a run at ``path``; the cell map."""
    built = build(row, store)
    path.write_bytes(built.content)
    return built.cell_map


def _named(ticker: str, store: KernelStore | None) -> str:
    if store is None or (issuer := store.issuer_id(ticker)) is None:
        return ticker
    return f"{name} ({ticker})" if (name := store.issuer_name(issuer)) else ticker


def _tabs(
    row: sqlite3.Row,
    detail: Mapping[str, Any],
    store: KernelStore | None,
    first: dt.date,
    *,
    started: bool,
) -> tuple[Tab, ...]:
    name, engine = _named(str(row["ticker"]), store), str(detail["engine"])
    units = dcf_tabs_other.UNITS.get(engine, "Millions, reporting currency")
    kind = "driver model" if engine in dcf_drivers.ENGINES else "model"
    year, notes = first.year, "Notes / sources"
    model = tuple(f"FY{year - n}A" for n in range(5, 0, -1))
    ahead = tuple(f"FY{year + n}E" for n in range(10))
    quarters = tuple(f"Q{q} FY{year - 1}A" for q in range(1, 5))
    quarters += tuple(f"Q{q} FY{year}A" for q in range(1, 4))
    return (
        Tab("How to Use", f"{name}: how to use this model", ("Topic", "Details"), (29.0, 166.0)),
        Tab("Color Code", "Color code", ("Color", "Meaning"), (26.0, 100.0)),
        Tab(
            _M,
            f"{name}: {kind}",
            (units, *model, *ahead, notes),
            (57.0, *[11.4] * 15, 142.0),
            cream=range(7, 17),
            partial=(7,) if started else (),
        ),
        Tab(
            _V,
            f"{name}: valuation",
            ("Item", *[""] * (VALUATION_NOTES - 2), notes),
            (57.0, *[12.0] * (VALUATION_NOTES - 2), 140.0),
        ),
        Tab(
            "Historicals",
            f"{name}: reported history",
            ("Millions, reporting currency", *model, *quarters, "Year to date", "Last 12m", notes),
            (63.0, *[12.5] * (HISTORY_NOTES - 2), 210.0),
        ),
    )


# --- the scenario in use ---------------------------------------------------------------------


def _number(chosen: str) -> float:
    return float(chosen[:1])


def _name(case: float) -> str:
    return ("Bear", "Base", "Bull")[int(case) - 1]


def _selector(d: Draft) -> None:
    d.section(_V, "1. Scenario, market data and balance sheet")
    note = "Choose the case the Model tab and the tables show; the value of each case stays"
    number = d.line(_V, "Scenario in use", note=note, name="selector")
    d.book.set(_V, number, 2, SELECTOR[1], Look("text", owner=True))
    d.book.options[_V, number, 2] = SELECTOR
    chosen = d.ref("selector")
    case = formula("VALUE(LEFT({0},1))", _number, chosen)
    d.line(_V, "Case number", {2: case}, fmt="n", name="case")
    if (a1(number, 2), a1(number + 1, 2)) != (SELECTOR_CELL, CASE_CELL):
        raise RuntimeError("the scenario selector moved")
    d.at["case:Valuation"] = (_V, number + 1, 2)
    d.book.set(_M, 3, 1, "Scenario in use")
    d.book.set(_M, 3, 2, d.ref("case"))
    d.at["case:Model"] = (_M, 3, 2)
    here = d.book.ref(_M, 3, 2)
    d.book.set(_M, 3, 3, formula('CHOOSE({0},"Bear","Base","Bull")', _name, here))
    d.book.set(_M, 2, 1, "Reported years, then the forecast of the scenario in use")
    units = dcf_tabs_other.UNITS.get(d.engine, "Millions in the reporting currency")
    d.book.set(_V, 2, 1, f"{units} unless a row says otherwise")
    d.book.set("Historicals", 2, 1, "Reported figures; costs and payments are shown as positive")


# --- section 9 -------------------------------------------------------------------------------


def _shown_test(d: Draft) -> None:
    """Every input of the run is a cell, or the workbook names each one that is not."""
    held = {k for k, v in d.inputs.items() if v is not None}
    unseen = sorted(held - {str(e["key"]) for e in d.entries})
    number = d.line(
        _V,
        "Inputs of the run that no cell shows",
        note="These keep the value of the run" if unseen else "Each input has a cell",
        name="unseen",
    )
    d.book.set(_V, number, 2, len(unseen))
    for key in unseen:
        words = f"{key}: {dcf_changes.words(d.ticker, d.engine, key, d.inputs)}"
        cells = {2: dcf_changes.figure(d.engine, key, d.inputs[key])}
        d.line(_V, f"Not in a cell, {words}", cells, fmt="text", name=f"unseen:{key}")


def _spoken(d: Draft, label: str, words: Any, name: str | None = None) -> None:
    """A row whose content is a sentence across the figures' columns."""
    number = d.line(_V, label, name=name)
    d.book.set(_V, number, 2, words, Look("text", align="left"))


_NONE = "None."
Sign = tuple[str, str, int, str]  # words, the row and column of a status, the state that is open


def _signs(d: Draft, years: Mapping[int, str]) -> dict[str, list[Sign]]:
    """Every status of the workbook that can be an open point, by the row that lists it."""
    tests: list[Sign] = []
    for name, words in (
        ("implied_growth_check", "Implied growth"),
        ("fade_check", "Fade range"),
        ("new_capital_check", "New capital"),
        ("test:sbc", "Stock compensation"),
        ("test:bridge", "Cash flow bridge"),
        ("test:parity", "Buyback parity"),
    ):
        tests += [(f"{words}, {c}", name, col, "REVIEW") for c, col in CASE_COL.items()]
    for name, words in (
        ("test:opening", "Opening revenue"),
        ("test:order", "Order of the cases"),
        ("test:centre", "Sensitivity table"),
        ("test:class", "Company class"),
    ):
        tests.append((words, name, 2, "REVIEW"))
    gaps = [
        (f"{words}, {head}", f"gap_state:{measure}", year + 1, "REVIEW")
        for measure, words in (("revenue", "Revenue"), ("eps", "EPS"))
        for year, head in years.items()
    ]
    guided = [(words, f"guided:{key}", 6, "REVIEW") for key, (words, _) in GUIDED.items()]
    labels = {row.number: row.label for row in d.book.tabs[_V].rows}
    rows = {name: labels[number] for name, (tab, number, _) in d.at.items() if tab == _V}
    fresh = [
        (f"{label}: {state}", name, 5, state)
        for name, label in rows.items()
        if name.startswith("fresh:")
        for state in ("STALE", "MISSING")
    ]
    limits = [
        (label.replace('"', "'"), name, 6, "CROSSED")
        for name, label in rows.items()
        if name.startswith("limit:")
    ]
    found = {"tests": tests, "gaps": gaps, "guided": guided, "fresh": fresh, "limits": limits}
    return {
        kind: [s for s in signs if s[1] in d.at and (*d.at[s[1]][:2], s[2]) in d.book.cells]
        for kind, signs in found.items()
    }


_LISTED = {
    "tests": "Tests that say REVIEW",
    "gaps": "Consensus gaps over the limit",
    "guided": "Outside company guidance",
    "fresh": "Evidence too old or missing",
    "limits": "Thesis limits crossed",
}


def _open_list(d: Draft, years: Mapping[int, str], kind: str) -> Any:
    """The open points of one kind in one sentence each, read from their status cells."""
    signs = _signs(d, years)[kind]
    if not signs:
        return _NONE
    if kind in ("guided", "limits"):
        untested = [
            name for _, name, col, _ in signs if now(d.book.value((*d.at[name][:2], col))) is None
        ]
        if len(untested) == len(signs):
            return "Not tested (no matching model line)."
    cells = [d.ref(name, col) for _, name, col, _ in signs]
    states = [state for *_, state in signs]
    parts = [
        iff(same(cell, state), f"{words}. ", "")
        for cell, (words, *_, state) in zip(cells, signs, strict=True)
    ]

    def clear(*held: Any) -> bool:
        return all(v != state for v, state in zip(held, states, strict=True))

    tests = ",".join(f'{{{n}}}<>"{state}"' for n, state in enumerate(states))
    return iff(formula(f"AND({tests})", clear, *cells), _NONE, joined(parts))


def _open_summary(d: Draft) -> Any:
    clear = both(*(same(d.ref(f"open:{kind}"), _NONE) for kind in _LISTED))
    return iff(clear, "None is known.", "The rows below list what is open.")


def _broken_words(x: dcf_readiness.Broken) -> str:
    shown = ", ".join(f"{figure} in {quarter} {cite}" for quarter, figure, cite in x.quarters)
    return f"{x.words}: {shown or 'no quarter is stored with the verdict'}."


def _thesis_reported(d: Draft) -> str:
    """What the reported quarters say of the thesis; the forecast has its own line."""
    found = dcf_readiness.broken_rules(d.store, d.ticker, d.on)
    if not found:
        return "No rule is broken in the last quarter that was judged"
    first = found[0]
    words = f"{first.words}: {first.quarters[0][1]}" if first.quarters else first.words
    more = f", and {len(found) - 1} more" if found[1:] else ""
    when = f" in {first.quarters[0][0]}" if first.quarters else ""
    return f"BROKEN{when}: {words}{more}. Read section 9 of Valuation before you use the value"


def _thesis_forecast(limits: Sequence[dcf_readiness.Limit]) -> str:
    """How many limits a case crosses, of those that a line of the model can test."""
    tested = [x for x in limits if x.tested]
    if not tested:
        return f"None of the {len(limits)} limits is tested: no line of the model measures them"
    crossed, others = sum(bool(x.crossed) for x in tested), len(limits) - len(tested)
    said = f"{crossed} of {len(tested)} tested limits crossed by the bear or base case"
    if others:
        said += f" ({others} more not tested: no line of the model measures them)"
    return f"{said}; see section 9 of Valuation"


def _open_points(
    d: Draft, years: Mapping[int, str], held: Sequence[dcf_readiness.Estimate]
) -> None:
    d.sub(_V, "Do not trust yet")
    found = [
        ("Thesis rule broken, as reported", _broken_words(x))
        for x in dcf_readiness.broken_rules(d.store, d.ticker, d.on)
    ]
    found += dcf_readiness.do_not_trust(d.store, d.row, d.on)
    for subject, words in found:
        _spoken(d, subject, words)
    if not found:
        _spoken(d, "Open points", partial(_open_summary, d))
    for kind, label in _LISTED.items():
        _spoken(d, label, partial(_open_list, d, years, kind), f"open:{kind}")
    for name, label in (
        ("implied_growth_check", "Implied growth test: bear, base, bull"),
        ("fade_check", "Fade range test: bear, base, bull"),
    ):
        if name in d.at:
            d.line(_V, label, {c: partial(d.ref, name, c) for c in (2, 3, 4)}, fmt="text")

    d.sub(_V, "Data freshness", {2: "Date", 3: "Days old", 4: "Limit", 5: "Status"})
    today = dt.date.fromisoformat(d.on)
    d.line(_V, "Date of this check", {2: today}, fmt="date", name="as_of")
    for item in dcf_readiness.freshness(d.store, d.row, held, d.on):
        number = d.line(_V, item.label, note=item.source, name=f"fresh:{item.key}")
        day = dt.date.fromisoformat(item.day) if item.day else None
        d.book.set(_V, number, 2, day, Look("date"))
        d.book.set(_V, number, 4, item.limit)
        if day is None:
            d.book.set(_V, number, 3, None)
            d.book.set(_V, number, 5, "MISSING", Look("text"))
            continue
        old = d.ref("as_of", fixed=True) - d.book.ref(_V, number, 2)
        d.book.set(_V, number, 3, old, Look("n"))
        late = d.book.ref(_V, number, 3) > d.book.ref(_V, number, 4)
        d.book.set(_V, number, 5, iff(late, "STALE", "OK"), Look("text"))

    heads = {2: "US$ a share", 3: "Of price"}
    d.sub(_V, "Rests on judgment, largest first", heads)
    ranked = dcf_readiness.judgments(d.engine, d.inputs)
    for j in ranked:
        number = d.line(_V, j.label, {2: j.effect}, fmt="usd", note=j.how, name=f"rests:{j.key}")
        price = d.ref("price", fixed=True)
        share = d.book.ref(_V, number, 2) / price if price.v else None
        d.book.set(_V, number, 3, share, Look("p"))
    if ranked and d.engine in dcf_drivers.ENGINES:
        words = "Fade years, return on new capital and long-run growth are judgments too"
        _spoken(d, "Inside the tests", f"{words}; they test the exit multiple.")
    elif ranked:
        words = (
            "Ranks only levers that move between bear, base and bull cases; shared inputs "
            "(discount rate, tax, capital intensity, corporate costs or shared multiples) "
            "stay fixed here — see section 8 for discount-rate sensitivity."
        )
        _spoken(d, "Scope of this list", words)
    if not ranked:
        d.line(_V, "Ranking", {2: None}, note="The run has no lever to rank")

    d.sub(_V, "Not modeled")
    spec = d.spec
    for item in spec.not_modeled if spec else ():
        _spoken(d, item, "Outside this model; no case includes it.")
    if spec is None or not spec.not_modeled:
        d.line(_V, "List", {2: None}, note="No list is stored for this company")

    heads = {2: "Bear year", 3: "Bear value", 4: "Base year", 5: "Base value", 6: "Status"}
    d.sub(_V, "Thesis limits a case crosses", heads)
    limits = dcf_readiness.thesis_limits(d.ticker, d.engine, d.inputs)
    for x in limits:
        number = d.line(_V, x.text, name=f"limit:{x.rule_id}")
        for col, case in ((2, "bear"), (4, "base")):
            year, value = x.crossed.get(case, (None, None))
            never = "None" if x.tested else None
            d.book.set(_V, number, col, years[year] if year else never, Look("text"))
            d.book.set(_V, number, col + 1, value, Look("p"))
        state = "CROSSED" if x.crossed else "OK" if x.tested else None
        d.book.set(_V, number, 6, state, Look("text"))
        words = "The limit is quarterly and the model yearly, so a crossing is a question"
        if x.since > 1:
            words = f"Tested from {years[x.since]}, the first year with a year before it. {words}"
        words = words if x.tested else "No line of the model has this measure"
        d.book.tabs[_V].rows[-1].note = words
    if not limits:
        d.line(_V, "Limits", {2: None}, note="No thesis with limits is stored")


# --- section 10 ------------------------------------------------------------------------------


def _dollars(d: Draft) -> bool:
    """Whether the model is in the units of the stored consensus."""
    return all(d.inputs.get(k) in (None, 1, 1.0) for k in ("adr_ratio", "fx_to_usd", "chf_per_usd"))


def _outside(
    d: Draft, years: Mapping[int, str], held: Sequence[dcf_readiness.Estimate], first: dt.date
) -> None:
    d.section(_V, "10. Consensus, guidance and peers")
    cols = {y: y + 1 for y in years}
    d.sub(_V, "Consensus against the base case", {cols[y]: head for y, head in years.items()})
    limit = "A larger gap needs a business reason; it never moves a lever by itself"
    cells = {2: dcf_readiness.CONSENSUS_GAP}
    d.line(_V, "Gap limit", cells, fmt="p0", note=limit, name="gap_limit", fill=FORECAST)
    why_rev = "No consensus is stored for the model's fiscal years"
    why_eps = why_rev if _dollars(d) else "The share or currency units differ from the consensus"
    revenue: str | None = "revenue"
    if d.engine not in dcf_drivers.ENGINES:
        revenue = dcf_tabs_other.consensus_line(d)
    for measure, words, line, fmt, why in (
        ("revenue", "Revenue", revenue, "n", why_rev),
        ("eps", "Non-GAAP earnings per share", "non_gaap_eps", "d2", why_eps),
    ):
        usable: Sequence[dcf_readiness.Estimate] = (
            held if measure == "revenue" or _dollars(d) else ()
        )
        found = [
            e for e in usable if e.measure == measure and ("base", line, e.year) in d.slots and line
        ]
        no_line = f"The model has no line for {words[:1].lower()}{words[1:]} as analysts state it"
        planned = any(k[1] == line for k in d.slots)
        _consensus(d, words, str(line), fmt, found, measure, why if planned else no_line)
    _guidance(d, dcf_readiness.guidance(d.store, d.ticker, first))
    _peers(d)


def _consensus(
    d: Draft,
    words: str,
    line: str,
    fmt: str,
    held: Sequence[dcf_readiness.Estimate],
    measure: str,
    why: str,
) -> None:
    found = {e.year + 1: e for e in held}
    cite = f"Oldest estimate [s:{held[0].row['id']}]" if held else why
    street = {c: e.value for c, e in found.items()} or {2: None}
    look: dict[str, Any] = {"fmt": fmt, "fill": FORECAST}
    d.line(_V, f"{words}, consensus", street, name=f"street:{measure}", note=cite, **look)
    if not found:
        return
    model = {c: partial(d.got, "base", line, c - 1) for c in found}
    d.line(_V, f"{words}, base case", model, fmt=fmt, name=f"model:{measure}")

    def gap(col: int) -> Any:
        return d.ref(f"model:{measure}", col) / d.ref(f"street:{measure}", col) - 1

    def state(col: int) -> Any:
        wide = abs(d.ref(f"gap:{measure}", col)) > d.ref("gap_limit", fixed=True)
        return iff(wide, "REVIEW", "OK")

    reason = d.reasons.get(f"consensus:{measure}")
    d.line(
        _V,
        f"{words}, base case over consensus",
        {c: partial(gap, c) for c in found},
        fmt="p",
        name=f"gap:{measure}",
        note=reason or "No reason for a gap is stored",
    )
    states = {c: partial(state, c) for c in found}
    d.line(_V, f"{words}, gap status", states, fmt="text", name=f"gap_state:{measure}")
    before = {c: e.ago for c, e in found.items() if e.ago is not None}
    if before:
        d.line(_V, f"{words}, consensus 90 days earlier", before, name=f"ago:{measure}", **look)
        moved = {
            c: partial(_change, d, f"street:{measure}", f"ago:{measure}", c, c) for c in before
        }
        d.line(_V, f"{words}, 90-day revision", moved, fmt="p")
    grown = {
        c: partial(_change, d, f"street:{measure}", f"street:{measure}", c, c - 1)
        for c in found
        if c - 1 in found
    }
    if grown:
        note = "How fast the consensus lets growth fade"
        d.line(_V, f"{words}, consensus growth", grown, fmt="p", note=note)


def _change(d: Draft, name: str, before: str, col: int, prior: int) -> Any:
    return d.ref(name, col) / d.ref(before, prior) - 1


GUIDED = {
    "revenue": ("Revenue", "n"),
    "subscription_revenue": ("Subscription revenue", "n"),
    "gaap_operating_margin": ("GAAP operating margin", "p"),
    "non_gaap_operating_margin": ("Non-GAAP operating margin", "p"),
    "adjusted_ebitda_margin": ("EBITDA margin before stock compensation", "p"),
    "capital_expenditure": ("Capital expenditure", "n"),
    "free_cash_flow_margin": ("Free cash flow margin before stock compensation", "p"),
    "non_gaap_eps": ("Non-GAAP earnings per share", "d2"),
}


def _guidance(d: Draft, held: Mapping[str, dcf_readiness.Guided]) -> None:
    heads = {2: "Base case", 3: "Low", 4: "High", 5: "Room", 6: "Status"}
    d.sub(_V, "Company guidance for the first forecast year", heads)
    spec = d.spec
    names = [k for k in GUIDED if k in held or (spec and k in spec.guidance_tests)]
    for key in names:
        label, fmt = GUIDED[key]
        number = d.line(_V, label, name=f"guided:{key}")
        d.book.set(_V, number, 2, partial(_guided_line, d, key), Look(fmt))
        found = held.get(key)
        if found is None:
            for col in range(3, 7):
                d.book.set(_V, number, col, None)
            d.book.tabs[_V].rows[-1].note = "No full-year guidance is stored for this line"
            continue
        room = dcf_readiness.GUIDANCE_ROOM * (1 if key.endswith("_margin") else abs(found.low))
        for col, value in ((3, found.low), (4, found.high), (5, room)):
            d.book.set(_V, number, col, value, Look(fmt))
        d.book.set(_V, number, 6, partial(_inside, d, number), Look("text"))
        reason = d.reasons.get(f"guidance:{key}")
        d.book.tabs[_V].rows[-1].note = f"{reason} {found.cite}" if reason else found.cite
    if not names:
        d.line(_V, "Guidance", {2: None}, note="No full-year guidance is stored")


def _guided_line(d: Draft, key: str) -> Any:
    if key == "subscription_revenue" and ("base", key, 1) not in d.slots:
        return None  # the engine gives total revenue here, which is another line
    return cast(dict[str, Any], d.out.get("guidance") or {}).get(key)


def _inside(d: Draft, number: int) -> Any:
    model, low, high, room = (d.book.ref(_V, number, c) for c in (2, 3, 4, 5))
    if model.v is None:
        return None
    return iff(model < low - room, "REVIEW", lambda: iff(model > high + room, "REVIEW", "OK"))


def _peers(d: Draft) -> None:
    d.sub(_V, "Peers, price over forward earnings", {2: "Multiple"})
    members, beside = dcf_readiness.peers(d.store, d.ticker, d.on)
    look: dict[str, Any] = {"fmt": "x1", "fill": FORECAST}
    for p in members:
        d.line(_V, p.ticker, {2: p.multiple}, note=p.cite, name=f"peer:{p.ticker}", **look)
    usable = [p for p in members if p.multiple is not None]
    enough = len(usable) >= dcf_readiness.MIN_PEERS
    first, last = (members[0].ticker, members[-1].ticker) if members else ("", "")
    note = dcf_readiness.members_note(p.ticker for p in usable)
    if not enough:
        note = f"Fewer than {dcf_readiness.MIN_PEERS} usable multiples, so no median"
    median = {2: (lambda: middle(_down(d, first, last))) if enough else None}
    d.line(_V, "Median", median, fmt="x1", note=note, name="peer_median", total=True)
    stored, words = dcf_readiness.stored_median(d.store, d.ticker, d.on, usable)
    d.line(_V, "Median of the last market update", {2: stored}, note=words, **look)
    if basis := valuation.peer_set(d.ticker)["basis"]:
        _spoken(d, "What the median holds", _sentence(basis))
    own = dcf_readiness.own_multiple(d.store, d.ticker, d.on)
    d.line(_V, "This company now", {2: own.now}, note=own.cite, name="own_multiple", **look)
    d.line(_V, "This company, median of its stored history", {2: own.usual}, note=own.span, **look)
    gap = {2: partial(_change, d, "own_multiple", "peer_median", 2, 2)}
    if enough and own.now is not None:
        d.line(_V, "This company over the median", gap, fmt="p")
    for p in beside:
        words = f"Outside the median: {str(p.reason).rstrip('.')}. {p.cite}"
        label = f"Shown beside: {p.ticker}"
        d.line(_V, label, {2: p.multiple}, note=words, name=f"beside:{p.ticker}", **look)
    shown = [p.ticker for p in beside if p.multiple is not None]
    if enough and shown:
        _widened(d, first, last, shown, own.now)
    _own_trailing(d)


def _sentence(words: str) -> str:
    return f"{words[:1].upper()}{words[1:].rstrip('.')}."


def _widened(d: Draft, first: str, last: str, shown: Sequence[str], own: float | None) -> None:
    """The median with the names beside it, and whether they turn the comparison."""

    def widened() -> X:
        others = [d.ref(f"beside:{t}") for t in shown]

        def median(held: Sequence[Any], *more: float) -> float:
            return now(middle(X("", v=[*held, *more])))

        spots = ",".join(f"{{{n}}}" for n in range(1, len(others) + 1))
        return formula(f"MEDIAN({{0}},{spots})", median, _down(d, first, last), *others)

    d.line(_V, "Median with the names shown beside", {2: widened}, fmt="x1", name="peer_wide")
    if own is not None:
        names3 = ("own_multiple", "peer_median", "peer_wide")
        test = 'IF(({0}>{1})=({0}>{2}),"No","Yes")'
        cell = {2: lambda: formula(test, _turns, *(d.ref(n) for n in names3))}
        d.line(_V, "Would they change the conclusion?", cell, fmt="text")


def _own_trailing(d: Draft) -> None:
    """The company's trailing multiple: the longer history, kept apart from the forward one."""
    d.sub(_V, "Own history, price over trailing GAAP earnings", {2: "Multiple"})
    held = dcf_readiness.own_trailing(d.store, d.ticker, d.on)
    if held is None:
        d.line(_V, "Trailing multiple now", {2: None}, note="No trailing multiple is stored")
        return
    look: dict[str, Any] = {"fmt": "x1", "fill": FORECAST}
    note = f"Another basis than the forward multiples above. {held.cite}"
    d.line(_V, "Trailing multiple now", {2: held.now}, note=note, name="own_trailing", **look)
    note = f"{held.span} {held.history}".strip()
    for words, value, day in (
        ("Lowest", held.low, held.low_on),
        ("Median", held.usual, ""),
        ("Highest", held.high, held.high_on),
    ):
        why = f"At the close of {day}. {note}" if day else note
        why = why if value is not None else "It is stored with the next market update"
        d.line(_V, f"{words} of its month-ends", {2: value}, note=why, **look)
    words = "Share of month-ends at or below today's multiple"
    d.line(_V, words, {2: held.share}, note=note, fmt="p0", fill=FORECAST)


def _turns(own: float, median: float, wide: float) -> str:
    return "No" if (own > median) == (own > wide) else "Yes"


def _down(d: Draft, first: str, last: str) -> X:
    """The multiples of the peer rows, one under the other."""
    top, end = d.at[f"peer:{first}"][1], d.at[f"peer:{last}"][1]
    cells = [d.book.ref(_V, n, 2) for n in range(top, end + 1)]
    return X(f"{cells[0].f}:{cells[-1].f.rpartition('!')[2]}", v=[c.v for c in cells])


# --- section 11 ------------------------------------------------------------------------------


def _changes(d: Draft) -> None:
    """The stored steps from the earlier run's value to this one (``detail_json.changes``)."""
    d.section(_V, "11. Change from the earlier run")
    held = cast(dict[str, Any], d.detail.get("changes") or {})
    if held:
        _steps(d, held)
    else:
        d.line(_V, "Steps", {2: None}, note="No comparison with an earlier run is stored")
    _owned(d)


def _steps(d: Draft, held: Mapping[str, Any]) -> None:
    d.sub(_V, BRIDGE, {2: "US$ a share"})
    first = d.line(_V, f"Value per share, run of {held['from_on']}", {2: held["before"]}, fmt="usd")
    for x in cast(list[dict[str, Any]], held["steps"]):
        d.line(_V, str(x["label"]), {2: x["effect"]}, fmt="usd", note=x["why"])
    end = d.line(_V, "Value per share of this run", {2: held["after"]}, fmt="usd", total=True)
    d.sub(_V, "Test of the steps")

    def left() -> X:
        cells = [d.book.ref(_V, n, 2) for n in range(first, end)]
        whole = X(f"{cells[0].f}:{cells[-1].f.rpartition('!')[2]}", v=[c.v for c in cells])
        return d.book.ref(_V, end, 2) - added(whole)

    note = "Zero: the steps add up. Their order sets the size of each step, never the sum"
    d.line(_V, "Change without a cause", {2: left}, fmt="usd", note=note)


def _owned(d: Draft) -> None:
    """The inputs the owner set, with the value the evidence or the model had first."""
    d.sub(_V, "Numbers the owner set", {2: "Before", 3: "Set to", 4: "Date"})
    source = cast(dict[str, Any], d.detail.get("source") or {})
    held: dict[str, list[dict[str, Any]]] = {}
    for x in cast(list[dict[str, Any]], source.get("overrides") or []):
        held.setdefault(str(x["key"]), []).append(x)
    formats = {str(e["key"]): str(e["fmt"]) for e in d.entries}
    for key, entries in sorted(held.items()):
        last, fmt = entries[-1], formats.get(key, "d2")
        note = textwrap.shorten(str(last["reason"] or "No reason is stored"), 128, placeholder="…")
        number = d.line(_V, dcf_changes.words(d.ticker, d.engine, key, d.inputs), note=note)
        for col, value in ((2, entries[0]["from"]), (3, last["to"])):
            shown = dt.date.fromordinal(int(value)) if fmt == "date" and value else value
            d.book.set(_V, number, col, shown, Look(fmt))
        d.book.set(_V, number, 4, dt.date.fromisoformat(str(last["at"])[:10]), Look("date"))
    if not held:
        d.line(_V, "Numbers", {2: None}, note="The owner changed no number of this model")


# --- the first two tabs ----------------------------------------------------------------------


def _how_to_use(d: Draft) -> None:
    def say(topic: str, words: Any) -> None:
        number = d.line("How to Use", topic)
        d.book.set("How to Use", number, 2, words, Look("text", align="left"))

    say("Purpose", "Turn the evidence and the open debates about the company into a value a share")
    say("Start here", "Read the value lines below, then the open points in section 9 of Valuation")
    say("Model", "Drivers to cash flow. The top follows the scenario in use; the end has each case")
    say("Valuation", "Market data, discounted cash flow, tests of the end value, returns and gaps")
    say("Historicals", "Reported years and quarters with their sources")
    say("Change a number", "Edit a yellow cell in Model or Valuation; keep the labels as they are")
    if d.engine in dcf_drivers.ENGINES:
        say("A year between", "Type over a year between two yellow cells to set that year alone")
    say(
        "Give a reason",
        "Write it in the notes cell of the row; it is stored with the number",
    )
    say("Scenario", "Choose the scenario in Valuation, cell B6; the three values do not move")
    tabs = dcf_tabs_driver if d.engine in dcf_drivers.ENGINES else dcf_tabs_other
    for topic, words in tabs.headline(d).items():
        say(topic, words)
    if ranked := dcf_readiness.judgments(d.engine, d.inputs):
        say("Rests most on", partial(_first_judgment, d, ranked[0]))
    limits = dcf_readiness.thesis_limits(d.ticker, d.engine, d.inputs)
    if limits:
        say("Thesis as reported", _thesis_reported(d))
    status = _thesis_forecast(limits) if limits else "No thesis with limits is stored"
    say("Thesis limits", status)
    for topic, words in tabs.said(d).items():
        say(topic, words)
    say("Ticker", d.ticker)
    say("Run number", int(d.row["id"]))
    say("Run date", str(d.row["observed_on"])[:10])
    say("Model type", dcf_changes.TITLES.get(d.engine, "Discounted cash flow"))
    say("Layout version", LAYOUT_VERSION)


def _first_judgment(d: Draft, first: dcf_readiness.Judgment) -> X:
    """The largest judgment moves the value one way: a held path stalls, a level is one case's."""
    worth = text(abs(d.ref(f"rests:{first.key}")), "$#,##0.00")
    lower = first.effect < 0
    side, way = ("Downside", "lowers") if lower else ("Upside", "raises")
    how = f"{first.how[:1].lower()}{first.how[1:]}"
    wider = "" if first.one_way else ", the wider of its two moves,"
    return joined(
        [f"{first.label}. {side} test: {how}{wider} {way} the value by ", worth, " a share"]
    )


COLORS: tuple[tuple[str, str, str, str | None], ...] = (
    ("Black", "A formula on this tab, in reported years and in forecasts", BLACK, None),
    ("Blue", "A typed number: reported figures, market data and cross-checks", BLUE, None),
    ("Green", "A link to another tab", GREEN, None),
    ("Grey n/a", "No figure exists; it is never a zero", GREY, None),
    ("Yellow", "A forecast assumption. Change these numbers to test your own view", BLUE, INPUT),
    ("Cream", "Forecast years, and typed numbers that only test the value", BLACK, FORECAST),
    ("Green shade", "The bear, base and bull cases side by side", BLACK, COMPARISON),
    ("Light blue", "A sub-section", BLACK, SUBSECTION),
    ("Dark blue", "A section", WHITE, SECTION),
    ("Blue header", "Column headings", WHITE, HEADER),
    ("Amber header", "A year with reported quarters and a forecast for the rest", WHITE, PARTIAL),
)


def _color_code(d: Draft) -> None:
    for word, meaning, color, fill in COLORS:
        number = d.line("Color Code", word)
        d.book.looks["Color Code", number, 1] = Look(color=color, fill=fill)
        d.book.set("Color Code", number, 2, meaning, Look("text", align="left"))


def _mark_unused(d: Draft) -> None:
    """An input that moves no value and no return of this run is a cross-check, not yellow. The
    note says so only on a row where no input does."""
    ends = [k for name in ("value_per_share", *_RETURNS) for k in _cells_of(d, name)]
    seen, todo = set[Key](), ends
    while todo:
        got = d.book.value(todo.pop())
        fresh = set(links(got.f, "")) - seen if isinstance(got, X) else set[Key]()
        seen |= fresh
        todo += fresh
    unused = [e for e in d.entries if e["owner"] and (e["tab"], e["row"], e["col"]) not in seen]
    used = {(tab, row) for tab, row, _ in seen}
    for e in unused:
        key = e["tab"], e["row"], e["col"]
        d.book.looks[key] = replace(d.book.looks[key], owner=False, fill=FORECAST)
        e["owner"] = False
        rows = d.book.tabs[str(e["tab"])].rows
        row = rows[int(e["row"]) - rows[0].number]
        if (e["tab"], e["row"]) not in used:
            row.note = row.note or "No value and no return of this run uses it"


_RETURNS = ("yearly_return", "owner_fcf_per_share", "return_year_6", "return_year_10")


def _cells_of(d: Draft, name: str) -> list[Key]:
    if name not in d.at:
        return []
    tab, number, _ = d.at[name]
    return [k for k in d.book.cells if k[:2] == (tab, number)]


_GAPS = {
    _M: "The run holds no input for this line",
    _V: "No figure exists for this line",
    "Historicals": "A part of this line has no stored figure",
}


def _explain_gaps(d: Draft) -> None:
    """A row without any figure, or with an input of zero, says why."""
    held: dict[tuple[str, int], list[Any]] = {}
    typed: dict[tuple[str, int], list[Any]] = {}
    for tab, number, _ in d.book.cells:
        held.setdefault((tab, number), [])
    for key in list(d.book.cells):
        got = d.book.value(key)
        held[key[0], key[1]].append(now(got))
        if not isinstance(got, X):
            typed.setdefault((key[0], key[1]), []).append(got)
    for name in (_M, _V, "Historicals"):
        for row in d.book.tabs[name].rows:
            cells = held.get((name, row.number))
            if cells and row.note is None and all(v is None for v in cells):
                row.note = _GAPS[name]
            elif row.note is None and any(
                isinstance(v, (int, float)) and v == 0 for v in typed.get((name, row.number), ())
            ):
                row.note = "Stated as 0 in the run's inputs"
