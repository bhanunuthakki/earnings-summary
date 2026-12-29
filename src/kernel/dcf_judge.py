"""``kernel eval dcf``: one DCF workbook graded blind against ``evals/rubrics/dcf_workbook.md``.

The judge sees the raw cells of the file, the stored row behind each cite and the evidence that
the workbook leaves out. It never sees how the file was built, which model wrote its assumptions
or an earlier grade. It returns scores and findings; code proves each finding against the file,
asks once more when one is false, and decides ``cleared``, ``not_cleared`` or ``hold``. The result
is a ``runs`` row (job ``dcf_workbook_grade``) for one file hash. CI makes no call.
"""

from __future__ import annotations

import datetime as dt
import functools
import hashlib
import io
import json
import re
import sqlite3
import tempfile
import zipfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException

from kernel import (
    commitments,
    dcf,
    dcf_check,
    dcf_readiness,
    dcf_workbook,
    llm,
    loop,
    modeleval,
    thesis,
    valuation,
)
from kernel.dcf_reading import (
    Cell,
    Reading,
    colour,
    fill,
    is_formula,
    is_number,
    run_of,
    shown,
)
from kernel.issuers import kernel_ticker
from kernel.store import KernelStore

JOB = "dcf_workbook_grade"
RUN_JOB = "dcf_run_grade"  # run-native grades; never stand for an unbuilt workbook
CALIBRATION = "dcf_workbook_calibration"  # seeded files; no reader page shows these
LAYOUT_VERSION = 1  # bump when workbook/run layout or notes change meaningfully
RUBRIC = Path(__file__).resolve().parent / "evals" / "rubrics" / "dcf_workbook.md"
PASS_MARK = 4.0
PACKET_CHARS = 600_000  # a longer packet is a hold: it is never cut
ROW_FIGURES = 6  # a cited row with more figures is not repeated: its cells are in the packet
QUOTE_CHARS = 400  # of a guidance quote: an old one can be a whole turn of a call
FACT_ROWS = (
    "A stored fact [f:...] is a reported and admitted figure of this company, in the currency of "
    "its unit, from the SEC company facts file, and its value is as the source states it, unless "
    "its row says otherwise. A us-gaap label is on the GAAP basis."
)
SEC_FACTS = "sec_companyfacts_snapshot"
GATE_COVERS = (
    "The gate also tests tabs, fills and row heights, approved functions, loops, constants typed in "
    "formulas, agreement with the stored run, stock compensation and lease cost charged once, "
    "quarters that add up to the year, buyback parity, a price and a Treasury yield that match "
    "their cited rows, peers that feed value and the steps of the change. Some of these tests apply "
    "only to a model built from business drivers. A test that is not listed above has no finding."
)
# What a market row's own record says of how it was measured.
MEASURED = ("trend", "method", "as_of", "months", "low", "median", "high", "low_on", "high_on")
MEASURED += ("first_month", "last_month", "used", "missing")
SEVERITIES = ("P0", "P1", "P2")
QUESTIONS = ("largest_judgment", "missing_peer", "notes_match")
QUOTE_ROOM = 0.02  # a rounded quote of a figure may be this far from it
_DIMENSION = re.compile(r"^## Dimension: (\w+)", re.MULTILINE)
_CITE = re.compile(r"\[(f|p|t|s):([A-Za-z0-9_.@-]+)\]")
_REF = re.compile(r"\[(?:f|p|t|s|e):[A-Za-z0-9_.@-]+\]")
_PLACE = re.compile(r"'?([^'!]+)'?!\$?([A-Z]{1,3})\$?([0-9]+)(?::\$?([A-Z]{1,3})\$?([0-9]+))?")
_RUN = re.compile(r"\[s:(\d+)\]")
# A model ID that states its version; an alias ("opus") can mean any model.
_FULL_ID = re.compile(r"claude-[a-z]+-\d+(-\d+)*|gemini-\d+(\.\d+)*(-[a-z0-9.]+)*")
NO_AUTHOR = "the author of the assumptions is not recorded"
Ask = Callable[[str], str]


def rubric() -> tuple[str, tuple[str, ...]]:
    """The rubric's text and the dimensions it scores."""
    text = RUBRIC.read_text("utf-8")
    return text, tuple(_DIMENSION.findall(text))


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# --- the packet ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Packet:
    text: str
    refs: frozenset[str]  # every cite the judge can use as evidence
    unresolved: tuple[str, ...]  # cites of the workbook that no stored row answers
    blocks: tuple[str, ...]
    read: Reading | None = None
    run_fields: Mapping[str, str] = field(default_factory=lambda: dict[str, str]())


@dataclass
class _Paper:
    """The lines of a packet, with a number for each one that has no cite of its own."""

    lines: list[str] = field(default_factory=list[str])
    refs: set[str] = field(default_factory=set[str])
    count: int = 0

    def head(self, text: str) -> None:
        self.lines += ["", f"## {text}"]

    def say(self, text: str) -> None:
        self.lines.append(text)

    def fact(self, held: object) -> None:
        self.count += 1
        self.refs.add(ref := f"[e:{self.count}]")
        self.say(f"{ref} {held if isinstance(held, str) else _json(held)}")

    def row(self, cite: str, held: Mapping[str, Any]) -> None:
        self.refs.add(cite)
        self.say(f"{cite} {_json(held)}")


def _json(held: object) -> str:
    return json.dumps(held, ensure_ascii=False, default=str)


def _some(held: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in held.items() if v not in (None, "", "{}")}


def _text(value: Any) -> str:
    """A cell value on one line, as the packet shows it."""
    if isinstance(value, dt.datetime):
        return value.date().isoformat() if value.time() == dt.time() else value.isoformat(" ")
    if is_number(value):
        return format(value, ".10g")
    return " ".join(str(value).split())


def _around(quote: str, figures: Iterable[float | None], metric: str) -> str:
    """The part of a long guidance quote that states one of ``figures``, where the most words of
    the metric's name are. Without the figure in it, the part nearest to those words."""
    text = " ".join(quote.split())
    if len(text) <= QUOTE_CHARS:
        return text
    # A quote states a figure in units, thousands, millions or billions, or a ratio as a percentage.
    wanted = [abs(v) / scale for v in figures if v for scale in (1.0, 1e3, 1e6, 1e9, 1e-2)]
    words = [w for w in metric.rpartition(":")[2].lower().split("_") if len(w) > 2]
    best, at = (False, 0), 0
    for m in re.finditer(r"\d[\d,]*(?:\.\d+)?|[A-Za-z]{3,}", text):
        start = max(0, min(m.start() - QUOTE_CHARS // 2, len(text) - QUOTE_CHARS))
        near = text[start : start + QUOTE_CHARS].lower()
        stated = float(m[0].replace(",", "")) if m[0][0].isdigit() else None
        found = stated is not None and any(abs(stated - v) <= 1e-9 * v for v in wanted)
        if (score := (found, sum(w in near for w in words))) > best:
            best, at = score, start
    cut = text[at : at + QUOTE_CHARS]
    return f"{'... ' if at else ''}{cut}{' ...' if at + QUOTE_CHARS < len(text) else ''}"


def _forms(p: _Paper, read: Reading) -> None:
    p.head("Form of the workbook")
    with zipfile.ZipFile(io.BytesIO(read.body)) as z:
        media = [n for n in z.namelist() if re.search(r"/(charts|media)/|comments|vba", n)]
    p.say(f"Charts, images, comments and macros: {', '.join(media) or 'none'}")
    p.say(f"Defined names: {', '.join(read.book.defined_names) or 'none'}")
    for ws in read.book.worksheets:
        heights: set[Any] = {x.height for x in ws.row_dimensions.values() if x.height is not None}
        hidden = [
            str(k)
            for held in (ws.row_dimensions, ws.column_dimensions)
            for k, x in held.items()
            if x.hidden
        ]
        cells: list[Any] = [c for row in ws.iter_rows() for c in row if c.value is not None]
        p.say(
            f"{ws.title}: {ws.sheet_state}; frozen panes: {ws.freeze_panes or 'none'}; merged "
            f"cells: {ws.merged_cells.ranges or 'none'}; conditional formats: "
            f"{len(ws.conditional_formatting)}; hidden rows or columns: {', '.join(hidden) or 'none'}"
            f"; row heights: {sorted(heights)}; fonts: {sorted({str(c.font.name) for c in cells})}; "
            f"wrapped cells: {sum(bool(c.alignment.wrap_text) for c in cells)}"
        )


def _cells(p: _Paper, read: Reading) -> None:
    styles: dict[tuple[str, str, str], str] = {}
    tabs: list[str] = []
    for ws in read.book.worksheets:
        tabs += ["", f"### Tab {ws.title}"]
        for row in ws.iter_rows():
            before = ""
            for c in cast(tuple[Any, ...], row):
                key: Cell = (ws.title, c.row, c.column)
                if (typed := read.typed.get(key)) is None:
                    continue
                look = fill(c) or "none", colour(c.font.color) or "default", c.number_format
                code = styles.setdefault(look, f"S{len(styles) + 1}")
                line = f"{c.coordinate} {'' if code == before else f'{{{code}}} '}{_text(typed)}"
                before = code
                if is_formula(typed):
                    got = read.figures.get(key)
                    line += f" -> {'no saved figure' if got is None else _text(got)}"
                tabs.append(line)
    p.head("Cells of the workbook")
    p.say(
        "One line for each cell that has content: address, {style}, what is typed in it. A cell "
        "without a {style} has the style of the cell before it in its row. A formula is followed "
        "by -> and its saved figure."
    )
    p.say("Styles (fill, font colour, number format):")
    p.lines += [f"{code}: {', '.join(look)}" for look, code in styles.items()]
    p.lines += tabs


class _Rows:
    """The stored row behind a cite, as the judge reads it. Each is read from the store once."""

    def __init__(self, store: KernelStore, ticker: str, cites: Iterable[tuple[str, str]]) -> None:
        self.store, self.ticker = store, ticker
        wanted: dict[str, list[int]] = {"f": [], "s": [], "p": []}
        for kind, name in cites:
            if kind in wanted and name.isdigit():
                wanted[kind].append(int(name))
        self.facts = {int(r["id"]): r for r in store.facts_by_id(wanted["f"])}
        self.series = {int(r["id"]): r for r in store.series_by_id(wanted["s"])}
        self.passages = {int(r["id"]): r for r in store.passages(ids=wanted["p"])}
        self.documents: dict[int, sqlite3.Row] = {}
        found = thesis.get(ticker)
        self.rules = found.rules if found else {}

    def get(self, kind: str, name: str) -> dict[str, Any] | None:
        if kind == "t":
            rule = self.rules.get(name)
            return None if rule is None else _rule(rule)
        if not name.isdigit():
            return None
        if kind == "f":
            return self.fact(self.facts.get(int(name)))
        if kind == "s":
            return self.observed(self.series.get(int(name)))
        return self.passage(self.passages.get(int(name)))

    def _document(self, number: Any) -> dict[str, Any]:
        if number is None:
            return {}
        if int(number) not in self.documents:
            self.documents |= {int(d["id"]): d for d in self.store.documents_by_id([int(number)])}
        held = self.documents.get(int(number))
        return {} if held is None else {
            f"document_{k}": held[k] and str(held[k])[:10] if k == "filed_at" else held[k]
            for k in ("kind", "period_end", "filed_at")
        }  # fmt: skip

    def fact(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        dates = " to ".join(str(row[k]) for k in ("period_start", "period_end") if row[k])
        plain = ("value", "text_value", "unit", "currency", "scale", "basis", "raw_label")
        plain += ("raw_value_text", "excerpt", "speaker", "kind", "status")
        held = {
            "ticker": self.store.ticker(int(row["issuer_id"])),
            "metric": row["metric_key"],
            "label": row["metric_label"],
            "dims": row["dims_json"],
            "period": ", ".join(x for x in (dates, row["period_type"]) if x),
        } | {k: row[k] for k in plain}
        usual = {  # what ``FACT_ROWS`` says once for all of them
            "ticker": self.ticker,
            "label": str(row["metric_key"]).rpartition(":")[2],
            "currency": row["unit"],
            "scale": "none",
            "basis": "GAAP" if str(row["raw_label"]).startswith("us-gaap:") else None,
            "kind": "reported",
            "status": "admitted",
        }
        held = {k: v for k, v in held.items() if usual.get(k) != v}
        if is_number(row["value"]) and _as_number(row["raw_value_text"]) == row["value"]:
            held["raw_value_text"] = None
        document = self._document(row["document_id"]) or {"document_kind": "none stored"}
        return _some(held | (document if document["document_kind"] != SEC_FACTS else {}))

    def observed(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        if row["kind"] == "dcf":  # a stored run: its own record is no evidence for a judge
            held = {k: row[k] for k in ("ticker", "observed_on", "value", "unit")}
            return {"stored_run": "an earlier or this DCF value per share", **held}
        detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
        out = {k: v for k, v in valuation.cited(row).items() if k != "cite"}
        out |= {k: detail[k] for k in MEASURED if detail.get(k) not in (None, "", [], {})}
        newest = self.store.series(
            str(row["series_key"]), start=row["observed_on"], end=row["observed_on"]
        )
        if newest and int(newest[-1]["id"]) != int(row["id"]):
            out["replaced_by"] = f"[s:{newest[-1]['id']}], value {newest[-1]['value']}"
        return _some({"series": row["series_key"], **out})

    def passage(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        held = {k: row[k] for k in ("kind", "speaker", "text")}
        return _some(held | self._document(row["document_id"]))


def _as_number(text: Any) -> float | None:
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _rule(rule: thesis.Rule) -> dict[str, Any]:
    names = ("kpi_name", "comparator", "threshold", "unit", "consecutive_periods", "narrative")
    return _some({k: getattr(rule, k) for k in names})


def _claims(read: Reading) -> Iterator[tuple[Cell, list[tuple[str, str]]]]:
    """Each cell that cites something, whether the cite is typed or a formula shows it."""
    for cell in sorted(read.typed):
        words = f"{read.typed[cell]} {read.figures.get(cell, '')}"
        if cites := list(dict.fromkeys(_CITE.findall(words))):
            yield cell, cites


def _sources(p: _Paper, read: Reading, rows: _Rows) -> list[str]:
    """Each cited claim with the stored rows behind it; gives back the cites without a row."""
    p.head("Cited claims, each with the stored row of its cites")
    p.say(FACT_ROWS)
    missing: list[str] = []
    for (tab, number, col), cites in _claims(read):
        p.say(
            f"{shown((tab, number, col))}, row {_text(read.typed.get((tab, number, 1), 'no label'))!r}:"
        )
        beside = sorted(k for k in read.figures if k[:2] == (tab, number) and k[2] not in (1, col))
        figures = [f"{get_column_letter(k[2])} {_text(read.figures[k])}" for k in beside]
        if len(figures) > ROW_FIGURES:
            p.say(f"  the row shows {len(figures)} figures, from {figures[0]} to {figures[-1]}")
        else:
            p.say(f"  the row shows {'; '.join(figures) or 'no figure'}")
        for kind, name in cites:
            cite = f"[{kind}:{name}]"
            if cite in p.refs:
                p.say(f"  {cite} is given above")
            elif (held := rows.get(kind, name)) is None:
                missing.append(cite)
                p.say(f"  {cite} HAS NO STORED ROW")
            else:
                p.row(cite, held)
    return list(dict.fromkeys(missing))


def _unused(
    p: _Paper, store: KernelStore, row: sqlite3.Row, read: Reading, rows: _Rows, on: str
) -> None:
    """What the store holds beside the workbook: a judge can only miss what it is not shown."""
    ticker = kernel_ticker(str(row["ticker"]))
    detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))

    def series(found: Iterable[sqlite3.Row], **more: Any) -> None:
        for x in found:
            if (cite := f"[s:{x['id']}]") not in p.refs or more:
                p.row(cite, (rows.observed(x) or {}) | more)

    def none_since(count: int) -> None:
        if len(p.lines) == count:
            p.say("None")

    p.head("Peers: the curated set, and each company with a stored forward P/E")
    group = valuation.peer_set(ticker)
    p.fact({"curated_set": group})
    labels = [
        _text(v) for (tab, _, col), v in read.typed.items() if tab == "Valuation" and col == 1
    ]
    others: list[sqlite3.Row] = []
    for name in store.series_tickers("valuation"):
        found = store.series(f"valuation:{name}:forward_pe", end=on, latest_only=True)
        if name == ticker:
            continue
        # The label is the ticker alone, or ends with it for a peer shown beside the median.
        if any(re.search(rf"(^|\W){re.escape(name)}$", x) for x in labels):
            series(found, peer=f"{name} has a row in Valuation")
        else:
            others += found
    p.say("Companies with no row in Valuation: forward P/E, its day and the fiscal year of its EPS")
    for x in others:
        p.refs.add(cite := f"[s:{x['id']}]")
        multiple = "n/a" if x["value"] is None else f"{x['value']:.4g}x"
        p.say(f"{cite} {x['ticker']} {multiple}, {x['observed_on']}, {x['period_end'] or 'n/a'}")

    p.head("The company's own multiples and measures that the workbook does not cite")
    start = len(p.lines)
    series(store.latest_series(ticker, "valuation", f"valuation:{ticker}:"))
    none_since(start)

    p.head("Thesis: every stored check of the newest judged quarter, and the limits in the model")
    issuer = store.issuer_id(ticker)
    periods = store.thesis_periods(issuer) if issuer is not None else []
    if issuer is None or not periods:
        p.fact("No thesis check is stored")
    else:
        kept = ("line_key", "status", "reason", "value", "unit", "comparator", "threshold", "soft")
        for x in store.thesis_checks(issuer, periods[0]):
            rule = rows.rules.get(str(x["line_key"]))
            p.fact(
                _some({"quarter": periods[0]} | {k: x[k] for k in kept})
                | ({"rule": _rule(rule)} if rule else {})
            )
    inputs = cast(dict[str, Any], detail.get("inputs") or {})
    for limit in dcf_readiness.thesis_limits(ticker, str(detail.get("engine")), inputs):
        p.fact(
            {"limit": limit.text, "name": limit.name, "tested_in_model": limit.tested}
            | {"first_year_crossed": {k: v[0] for k, v in limit.crossed.items()}}
        )

    p.head("Latest guidance for periods that end after the run")
    day = str(row["observed_on"])[:10]
    claims = [c for c in commitments.claims(store, ticker) if c.target[:10] >= day]
    p.say(
        f"The latest statement for each metric and period. ... marks a quote cut to {QUOTE_CHARS} "
        "characters around its figure"
    )
    for c in claims:
        held = {"metric": c.metric_key, "made": c.made, "for_period_end": c.target, "span": c.span}
        held |= {"comparator": c.comparator, "low": c.low, "high": c.high, "unit": c.unit}
        quote = _around(c.quote, (c.low, c.high), c.metric_key)
        p.row(f"[f:{c.fact_id}]", _some({**held, "quote": quote, "speaker": c.speaker}))
    if not claims:
        p.fact("No guidance is stored for a period that ends after the run")

    p.head("The latest reported figure of each financial line that the workbook does not cite")
    start = len(p.lines)
    keys = store.issuer_metric_keys(issuer) if issuer is not None else []
    lines = [k for k in keys if k.startswith("fin:")]
    newest: dict[str, Any] = {}
    for f in dcf_readiness.reported(store, ticker, lines, on):
        if f.metric_key not in newest or f.period_end >= newest[f.metric_key].period_end:
            newest[f.metric_key] = f
    for x in store.facts_by_id([f.fact_id for f in newest.values()]):
        if (cite := f"[f:{x['id']}]") not in p.refs:
            p.row(cite, rows.fact(x) or {})
    none_since(start)
    unlisted = [k for k in keys if not k.startswith(("fin:", "claim:"))]
    p.say(f"Other stored metrics, not listed here: {len(unlisted)}")

    p.head("Newest market rows that the workbook does not cite")
    start = len(p.lines)
    series(store.series(f"price:{ticker}", end=on, latest_only=True))
    series(store.series(dcf.US_10Y, end=on, latest_only=True))
    series(store.latest_series(ticker, "consensus", f"consensus:{ticker}:"))
    none_since(start)


def packet(
    store: KernelStore, row: sqlite3.Row, path: Path, *, on: str, gate: bool = True
) -> Packet:
    """Everything the judge sees of the workbook at ``path``, made from the stored run ``row``."""
    read = Reading(path)
    ticker = kernel_ticker(str(row["ticker"]))
    p = _Paper()
    p.say(f"Company: {ticker}. Date of this review: {on}.")
    _forms(p, read)
    _cells(p, read)
    rows = _Rows(store, ticker, {c for _, cites in _claims(read) for c in cites})
    missing = _sources(p, read, rows)
    _unused(p, store, row, read, rows, on)
    detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
    outputs = cast(dict[str, Any], detail.get("outputs") or {})
    if isinstance(outputs.get("exit"), dict):
        p.head("Exit returns (paid_out, constant shares)")
        for case, horizons in sorted(cast(dict[str, Any], outputs["exit"]).items()):
            if isinstance(horizons, dict):
                for h_key, entry in sorted(cast(dict[str, Any], horizons).items()):
                    p.fact({"case": case, "horizon": h_key, **cast(dict[str, Any], entry)})
    if isinstance(detail.get("history"), dict):
        _emit_history(p, cast(dict[str, Any], detail["history"]), fields=None)
    blocks: tuple[str, ...] = ()
    if gate:
        report = dcf_check.check(store, row, path)
        blocks = tuple(str(f) for f in report.blocks)
        p.head("Results of the gate (facts from code)")
        for found in report.findings:
            p.fact(str(found))
        p.say(GATE_COVERS)
    return Packet("\n".join(p.lines), frozenset(p.refs), tuple(missing), blocks, read)


def _emit_history(p: _Paper, hist: Mapping[str, Any], *, fields: dict[str, str] | None) -> None:
    """Compact historicals section printed once (drops ytd/prior_ytd internal slots)."""
    p.head("Historical record (tiers, definitions, breaks)")
    cols = cast(list[str], hist.get("columns") or [])
    p.fact({"columns": cols, "breaks": hist.get("breaks") or []})
    for row in cast(list[dict[str, Any]], hist.get("rows") or []):
        rk = str(row.get("key") or "")
        cells = cast(dict[str, Any], row.get("cells") or {})
        shown_cells = {c: cells[c] for c in cols if c in cells}
        summary: dict[str, Any] = {
            "key": rk,
            "label": row.get("label"),
            "definition_id": row.get("definition_id"),
            "unit": row.get("unit"),
            "cells": shown_cells,
        }
        if fields is not None:
            text = _json(summary)
            addr = f"run:history:{rk}"
            fields[addr] = text
            p.say(f"{addr}: {text}")
        else:
            p.fact(summary)


def packet_run(store: KernelStore, row: sqlite3.Row, *, on: str, gate: bool = True) -> Packet:
    """Blind judge packet built directly from a stored DCF run (no ``.xlsx`` required)."""
    ticker = kernel_ticker(str(row["ticker"]))
    detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
    inputs = cast(dict[str, Any], detail.get("inputs") or {})
    outputs = cast(dict[str, Any], detail.get("outputs") or {})
    source = cast(dict[str, Any], detail.get("source") or {})
    fields: dict[str, str] = {}
    p = _Paper()
    p.say(f"Company: {ticker}. Date of this review: {on}. Engine: {detail.get('engine')}.")

    def emit(addr: str, val: object) -> None:
        text = _json(cast(object, val)) if isinstance(val, (dict, list)) else _text(val)
        fields[addr] = text
        p.say(f"{addr}: {text}")

    p.head("Model inputs")
    for k in sorted(inputs):
        emit(f"run:inputs:{k}", inputs[k])

    p.head("Valuation and outputs")
    for k in sorted(outputs):
        if k in ("rows", "exit"):
            continue
        emit(f"run:outputs:{k}", outputs[k])
    if isinstance(detail.get("scenarios"), dict):
        for case_key, case_val in sorted(cast(dict[str, Any], detail["scenarios"]).items()):
            emit(f"run:scenarios:{case_key}", case_val)

    if isinstance(outputs.get("exit"), dict):
        p.head("Exit returns (paid_out, constant shares)")
        for case, horizons in sorted(cast(dict[str, Any], outputs["exit"]).items()):
            if not isinstance(horizons, dict):
                continue
            for h_key, entry in sorted(cast(dict[str, Any], horizons).items()):
                emit(f"run:exit:{case}:{h_key}", entry)

    if isinstance(outputs.get("rows"), list):
        p.head("Base forecast rows")
        for r in cast(list[dict[str, Any]], outputs["rows"]):
            emit(f"run:rows:y{r.get('year')}", r)

    if isinstance(detail.get("history"), dict):
        _emit_history(p, cast(dict[str, Any], detail["history"]), fields=fields)

    # Include assumption prose/records without exposing model or build log
    ap = cast(dict[str, Any], source.get("assumption_pass") or {})
    if ap:
        p.head("Assumption rationale")
        prose = cast(dict[str, Any], ap.get("prose") or {})
        for k in ("narrative", "reasoning", "consensus_comparison", "main_risks"):
            val = prose.get(k) or ap.get(k)
            if val:
                emit(f"run:assumption:{k}", val)
        why = ap.get("why")
        if isinstance(why, dict):
            for fld, rec in sorted(cast(dict[str, Any], why).items()):
                emit(f"run:assumption:record:{fld}", rec)
        for rec in cast(list[dict[str, Any]], ap.get("records") or []):
            emit(f"run:assumption:record:{rec.get('field', 'unknown')}", rec)

    cites: list[tuple[str, str]] = []
    for text_val in fields.values():
        cites.extend(_CITE.findall(text_val))
    cites = list(dict.fromkeys(cites))
    rows = _Rows(store, ticker, cites)
    missing: list[str] = []
    if cites:
        p.head("Cited stored rows")
        p.say(FACT_ROWS)
        for kind, name in cites:
            cite = f"[{kind}:{name}]"
            if cite in p.refs:
                continue
            if (held := rows.get(kind, name)) is None:
                missing.append(cite)
                p.say(f"  {cite} HAS NO STORED ROW")
            else:
                p.row(cite, held)

    # Market, peer, and historical multiple context for comps/lifecycle grounding
    p.head("Peers and market context")
    p.fact({"curated_set": valuation.peer_set(ticker)})
    median_peers, beside_peers = dcf_readiness.peers(store, ticker, on)
    for peer in (*median_peers, *beside_peers):
        p.fact(
            _some(
                {
                    "peer": peer.ticker,
                    "forward_pe": peer.multiple,
                    "cite": peer.cite,
                    "outside_median_reason": peer.reason,
                }
            )
        )
    own_mult = dcf_readiness.own_multiple(store, ticker, on)
    if own_mult.now is not None:
        p.fact(
            _some(
                {
                    "own_forward_pe": own_mult.now,
                    "historical_median": own_mult.usual,
                    "span": own_mult.span,
                    "cite": own_mult.cite,
                }
            )
        )
    if (past_mult := dcf_readiness.own_trailing(store, ticker, on)) is not None:
        p.fact(
            _some(
                {
                    "own_trailing_gaap_pe": past_mult.now,
                    "low": past_mult.low,
                    "median": past_mult.usual,
                    "high": past_mult.high,
                    "span": past_mult.span,
                    "cite": past_mult.cite,
                }
            )
        )
    for series_row in store.series(f"price:{ticker}", end=on, latest_only=True):
        if (cite := f"[s:{series_row['id']}]") not in p.refs:
            p.row(cite, rows.observed(series_row) or {})
    for series_row in store.series(dcf.US_10Y, end=on, latest_only=True):
        if (cite := f"[s:{series_row['id']}]") not in p.refs:
            p.row(cite, rows.observed(series_row) or {})
    for series_row in store.latest_series(ticker, "consensus", f"consensus:{ticker}:"):
        if (cite := f"[s:{series_row['id']}]") not in p.refs:
            p.row(cite, rows.observed(series_row) or {})

    blocks: tuple[str, ...] = ()
    if gate:
        report = dcf_check.check_run(store, row, on=on)
        blocks = tuple(str(f) for f in report.blocks)
        p.head("Results of the gate (facts from code)")
        for found in report.findings:
            p.fact(str(found))
    return Packet("\n".join(p.lines), frozenset(p.refs), tuple(missing), blocks, None, fields)


# --- the reply -------------------------------------------------------------------------------


def _place(text: str) -> list[Cell] | None:
    """The cell an address names, or both ends of a range."""
    if (m := _PLACE.fullmatch(text.strip())) is None:
        return None
    ends = [(m[2], m[3])] + ([(m[4], m[5])] if m[4] else [])
    return [(m[1].strip(), int(row), _number(col)) for col, row in ends]


def _number(col: str) -> int:
    return functools.reduce(lambda n, letter: n * 26 + ord(letter) - 64, col, 0)


def _same_figure(said: str, value: float) -> bool:
    """A figure as the judge printed it: rounded to the places it shows, or as a percent."""
    m = re.fullmatch(r"\$?(-?)\$?([0-9][0-9,]*(?:\.([0-9]+))?)(%|x)?", said.replace("US$", "$"))
    if m is None:
        return False
    quoted = float(m[1] + m[2].replace(",", ""))
    real = value * 100 if m[4] == "%" else value
    near = abs(quoted - real) <= QUOTE_ROOM * abs(real)
    return near and abs(quoted - real) <= 0.5000001 * 10 ** -len(m[3] or "")


def _quoted(read: Reading, cell: Cell, quote: str) -> bool:
    """Whether the cell holds the quote: all of it, or whole words of its text."""
    said = _text(quote)
    for value in (read.typed.get(cell), read.figures.get(cell)):
        if value is None:
            continue
        if is_number(value) and _same_figure(said, value):
            return True
        text = _text(value)
        if said == text:
            return True
        edge = r"(?<![\w])(?<!\d[.,])" if said[:1].isalnum() else ""
        tail = r"(?!\w)(?![.,]\d)" if said[-1:].isalnum() else ""
        if len(said) >= 3 and re.search(edge + re.escape(said) + tail, text):
            return True
    return False


def _quoted_text(text: str, quote: str) -> bool:
    said = _text(quote)
    if said == text:
        return True
    edge = r"(?<![\w])(?<!\d[.,])" if said[:1].isalnum() else ""
    tail = r"(?!\w)(?![.,]\d)" if said[-1:].isalnum() else ""
    return len(said) >= 3 and bool(re.search(edge + re.escape(said) + tail, text))


def _fault(p: Packet, found: Any, dimensions: Sequence[str]) -> str | None:
    """Why a finding cannot stand, or None when code can prove what it points to."""
    if not isinstance(found, dict):
        return "is not an object"
    x = cast(dict[str, Any], found)
    for name in ("cell", "quote", "defect", "effect"):
        if not isinstance(x.get(name), (str, int, float)) or not str(x[name]).strip():
            return f"has no {name}"
    if x.get("severity") not in SEVERITIES:
        return f"has the severity {x.get('severity')!r}; use P0, P1 or P2"
    if x.get("dimension") not in dimensions:
        return f"has the dimension {x.get('dimension')!r}, which the rubric does not name"
    addr = str(x["cell"]).strip()
    if addr in p.run_fields:
        if not _quoted_text(p.run_fields[addr], str(x["quote"])):
            return f"quotes {str(x['quote'])!r}, which {addr} does not contain"
    else:
        at = _place(addr)
        if at is None or len(at) != 1:
            return f"names {x['cell']!r}, which is not one cell address"
        if p.read is None or at[0] not in p.read.typed:
            return f"names {x['cell']}, which is empty or not in the workbook"
        if not _quoted(p.read, at[0], str(x["quote"])):
            return f"quotes {str(x['quote'])!r}, which {x['cell']} does not contain"
    proof = x.get("evidence")
    if not isinstance(proof, list) or not proof:
        return "has no evidence"
    for item in cast(list[Any], proof):
        token = str(item).strip()
        cells = _place(token)
        known = (
            token in p.refs
            or token in p.run_fields
            or (p.read is not None and cells and all(c in p.read.typed for c in cells))
        )
        if not known:
            return f"gives the evidence {item!r}, which is no cite of the packet and no filled cell"
    return None


def parse(p: Packet, text: str, dimensions: Sequence[str]) -> tuple[dict[str, Any], list[str]]:
    """The scores, answers and findings of a reply, and every fault in it. Nothing else that the
    judge says is kept, so a verdict in its words has no effect."""
    start, end = text.find("{"), text.rfind("}")
    try:
        loaded: object = json.loads(text[start : end + 1]) if 0 <= start < end else None
    except ValueError:
        loaded = None
    if not isinstance(loaded, dict):
        return {}, ["The reply is not one JSON object"]
    reply = cast(dict[str, Any], loaded)
    faults: list[str] = []
    given: Any = reply.get("scores")
    scores = cast(dict[str, Any], given) if isinstance(given, dict) else {}
    for name in dimensions:
        if not is_number(score := scores.get(name)) or not 1 <= score <= 5:
            faults.append(f"scores.{name} is not a number from 1 to 5")
    faults += [f"scores.{k} is no dimension of the rubric" for k in scores if k not in dimensions]
    said: Any = reply.get("questions")
    answers = cast(dict[str, Any], said) if isinstance(said, dict) else {}
    for name in QUESTIONS:
        if not isinstance(answers.get(name), str) or not answers[name].strip():
            faults.append(f"questions.{name} has no answer")
    listed: Any = reply.get("findings")
    if not isinstance(listed, list):
        return {}, [*faults, "findings is not a list"]
    findings = cast(list[Any], listed)
    for n, found in enumerate(findings, 1):
        if why := _fault(p, found, dimensions):
            faults.append(f"Finding {n} {why}")
    if faults:
        return {}, faults
    kept = ("cell", "quote", "severity", "dimension", "defect", "effect")
    return {
        "scores": {k: float(scores[k]) for k in dimensions},
        "questions": {k: str(answers[k]).strip() for k in QUESTIONS},
        "findings": [
            {k: str(x[k]).strip() for k in kept} | {"evidence": [str(e) for e in x["evidence"]]}
            for x in cast(list[dict[str, Any]], findings)
        ],
    }, []


def prompt(p: Packet) -> str:
    return f"{loop.skill('dcf-judge')}\n\n{rubric()[0]}\n\n# Packet\n\n{p.text}\n"


def _again(first: str, reply: str, faults: Sequence[str]) -> str:
    listed = "\n".join(f"- {f}" for f in faults)
    return (
        f"{first}\n# Your last reply\n\n{reply}\n\n# Faults that code found in it\n\n{listed}\n\n"
        "Return the full JSON object again. Correct each fault from the packet, or remove a "
        "finding that the packet does not support. Change nothing else.\n"
    )


def open_findings(detail: Mapping[str, Any]) -> list[tuple[int, dict[str, Any]]]:
    """The P0 and P1 findings that count against the workbook, with their numbers. A P1 that the
    owner accepted does not; a P0 always does."""
    held = cast(list[dict[str, Any]], detail.get("accepted") or [])
    accepted = {int(a["finding"]) for a in held}
    return [
        (n, f)
        for n, f in enumerate(cast(list[dict[str, Any]], detail.get("findings") or []), 1)
        if f["severity"] == "P0" or (f["severity"] == "P1" and n not in accepted)
    ]


def verdict(detail: Mapping[str, Any]) -> tuple[str, str]:
    """``cleared`` or ``not_cleared``, from the scores and findings alone, with the reason. The
    reason also says when no stored author proves that the judge is another model."""
    why: list[str] = []
    if blocks := detail.get("blocks"):
        why.append(f"the gate has {len(blocks)} block(s)")
    found = [f["severity"] for _, f in open_findings(detail)]
    why += [f"{found.count(s)} open {s}" for s in SEVERITIES if s in found]
    scores = cast(dict[str, float], detail["scores"])
    why += [f"{k} scored {v:g}, below {PASS_MARK:g}" for k, v in scores.items() if v < PASS_MARK]
    result = "not_cleared" if why else "cleared"
    if detail.get("author_known") is False:
        why = [*(why or ["no score, finding or block is against it"]), NO_AUTHOR]
    return result, "; ".join(why) or "every condition is met"


# --- who wrote the assumptions, and whether a grade still stands -------------------------------


def _source(row: sqlite3.Row) -> dict[str, Any]:
    held = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
    return cast(dict[str, Any], held.get("source") or {})


def _parent(store: KernelStore, row: sqlite3.Row) -> sqlite3.Row | None:
    named = _RUN.search(str(_source(row).get("from_run")))
    found = store.series_by_id([int(named[1])]) if named else []
    return found[0] if found and found[0]["kind"] == "dcf" else None


def _lineage(store: KernelStore, row: sqlite3.Row) -> Iterator[sqlite3.Row]:
    """The run and each run it was made from, newest first."""
    seen: set[int] = set()
    at: sqlite3.Row | None = row
    while at is not None and int(at["id"]) not in seen:
        seen.add(int(at["id"]))
        yield at
        at = _parent(store, at)


def authors(store: KernelStore, row: sqlite3.Row) -> list[str]:
    """Each model that wrote assumptions of this run or of a run behind it."""
    found: list[str] = []
    for made in _lineage(store, row):
        at: Any = _source(made)
        while isinstance(at, dict):  # a price refresh keeps the source of its inputs inside its own
            source = cast(dict[str, Any], at)
            done: Any = source.get("assumption_pass")
            if isinstance(done, dict) and (name := cast(dict[str, Any], done).get("model")):
                found.append(str(name))
            at = source.get("inputs_from")
    return list(dict.fromkeys(found))


def _model(name: str) -> str:
    """A model without its provider, context size and date, so two spellings of one model are
    equal."""
    bare = name.strip().lower().rpartition("/")[2]
    return re.sub(r"-\d{8}$", "", re.sub(r"\[[^\]]*\]$", "", bare))


def _model_markers(name: str) -> set[str]:
    """Raw ID plus common display spellings (e.g. 'opus 5.6' for 'claude-opus-5-6')."""
    base = _model(name)
    out = {base}
    if m := re.fullmatch(r"claude-([a-z]+)-(\d+)-(\d+)", base):
        out.add(f"{m[1]} {m[2]}.{m[3]}")
    if m := re.fullmatch(r"gemini-(\d+)-([a-z]+)(?:-[a-z]+)?", base):
        out.add(f"gemini {m[1]} {m[2]}")
    return out


def _same_family(judge_model: str, wrote: Sequence[str]) -> bool:
    return modeleval.family(judge_model) in {modeleval.family(name) for name in wrote}


def _full_id(name: str) -> bool:
    return _FULL_ID.fullmatch(_model(name)) is not None


def _builder(ticker: str) -> str:
    """The layout version, peer set and company spec behind a graded DCF."""
    held = [f"layout:{LAYOUT_VERSION}", json.dumps(valuation.peer_set(ticker), sort_keys=True)]
    spec = Path(__file__).with_name("dcf_specs") / f"{ticker}.json"
    return _sha("\n".join([*held, spec.read_text("utf-8") if spec.is_file() else ""]))


@dataclass(frozen=True)
class Standing:
    """A grade of a company and whether it still speaks for the latest run. ``earlier`` is the
    last completed grade of the kernel's own file, where the latest one is a hold or is for an
    edited file. It is for a reader to show beside the latest one, and never replaces it."""

    id: int
    detail: dict[str, Any]
    valid: bool
    words: str
    earlier: Standing | None = None

    @property
    def result(self) -> str:
        return str(self.detail["result"])


def standing(store: KernelStore, ticker: str, *, job: str = JOB) -> Standing | None:
    """The latest stored grade for ``job``. It holds for its run, and for a run that only took a
    new price; any other new run, and any change of what the workbook shows, ends it."""
    ticker = kernel_ticker(ticker)
    held = [(int(r["id"]), json.loads(r["detail_json"] or "{}")) for r in store.runs(job)]
    mine = [(n, cast(dict[str, Any], d)) for n, d in held if d.get("ticker") == ticker]
    latest = dcf.latest(store, ticker)
    if not mine or latest is None:
        return None
    newest = _stands(store, ticker, latest, *mine[-1])
    if newest.result not in {"hold", "review_note"} and newest.detail["as_stored"]:
        return newest
    for number, detail in reversed(mine[:-1]):
        if detail["result"] not in {"hold", "review_note"} and detail["as_stored"]:
            return replace(newest, earlier=_stands(store, ticker, latest, number, detail))
    return newest


def run_standing(store: KernelStore, ticker: str) -> Standing | None:
    """The latest stored run-native grade (never stands for an unbuilt workbook)."""
    return standing(store, ticker, job=RUN_JOB)


def is_cleared(store: KernelStore, ticker: str) -> bool:
    """Whether the latest DCF has a valid independent ``cleared`` grade (workbook or run-native)."""
    for job in (JOB, RUN_JOB):
        held = standing(store, ticker, job=job)
        if held is not None and held.valid and held.result == "cleared":
            return True
    return False


def _stands(
    store: KernelStore, ticker: str, latest: sqlite3.Row, number: int, detail: dict[str, Any]
) -> Standing:
    judged = f"judged on {detail['judged_on']}"
    if detail.get("author_known") is False:
        judged += f" ({NO_AUTHOR})"
    if not detail["as_stored"]:
        return Standing(number, detail, False, f"{judged}, for an edited file and not for this run")
    if detail["builder_sha256"] != _builder(ticker):
        words = f"{judged}; the layout or notes of the workbook changed, so it is no longer valid"
        return Standing(number, detail, False, words)
    for made in _lineage(store, latest):
        if int(made["id"]) == int(detail["run_id"]):
            words = judged if made["id"] == latest["id"] else f"{judged}, price updated"
            return Standing(number, detail, True, words)
        if _source(made).get("kind") != "price_refresh":
            break
    words = f"{judged} for run [s:{detail['run_id']}]; the model changed, so it is no longer valid"
    return Standing(number, detail, False, f"{words} for the latest run [s:{latest['id']}]")


# --- the verbs -------------------------------------------------------------------------------


def _save(store: KernelStore, job: str, started: str, detail: dict[str, Any]) -> dict[str, Any]:
    own = not store.in_transaction
    if own:
        store.begin()
    number = store.insert_one(
        "runs",
        {
            "job": job,
            "started_at": started,
            "ended_at": _now(),
            "status": "failed" if detail["result"] == "hold" else "ok",
            "reason_code": detail["reason_code"],
            "detail_json": json.dumps(detail, ensure_ascii=False),
        },
    )
    if own:
        store.commit()
    return {"id": number, **detail}


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def _as_stored(store: KernelStore, row: sqlite3.Row, read: Reading) -> bool:
    """Whether the file is the one the kernel writes for this run on the file's own date."""
    found = read.find(
        "Valuation", "9. Tests and open points", "Data freshness", "Date of this check"
    )
    made = read.figure(found[0], 2) if len(found) == 1 else None
    if not isinstance(made, dt.datetime):
        return False
    fresh = Reading(dcf_workbook.build(row, store, made.date().isoformat()).content)
    return {k: _text(v) for k, v in fresh.typed.items()} == {
        k: _text(v) for k, v in read.typed.items()
    }


def _independence(same_fam: bool, wrote: Sequence[str]) -> str:
    if not wrote:
        return "unknown_author"
    return "same_family_override" if same_fam else modeleval.CROSS


def grade(
    store: KernelStore,
    ticker: str,
    judge_model: str,
    ask: Ask,
    *,
    on: str,
    path: Path | None = None,
    gate: bool = True,
    allow_same_family: bool = False,
) -> dict[str, Any]:
    """Judge the workbook at ``path``, or the one of the latest run, and store the result. Without
    the ``gate`` its results stay out of the packet and the row is a calibration row: a seeded
    fault that code already names does not test the judge."""
    if not _full_id(judge_model):
        raise ValueError(
            f"{judge_model!r} is not a full model ID, so code cannot prove that the judge is not the "
            "author; name the version with --judge, for example claude-<family>-<version>"
        )
    ticker = kernel_ticker(ticker)
    with tempfile.TemporaryDirectory() as folder:
        if path is None:
            row = dcf.latest(store, ticker)
            if row is None:
                raise dcf.DcfError(f"no DCF stored for {ticker}")
            file = dcf.export_sheet(row, Path(folder) / "workbook.xlsx", store)
        else:
            file = path
        try:
            read = Reading(file)
        except (OSError, zipfile.BadZipFile, InvalidFileException, KeyError) as error:
            raise dcf.DcfError(f"{file.name} cannot be read as a workbook") from error
        row = run_of(store, ticker, read)
        wrote = authors(store, row)
        same_fam = _same_family(judge_model, wrote)
        if same_fam and not allow_same_family:
            raise ValueError(
                f"{judge_model} shares a model family with the author of this run "
                f"({', '.join(wrote)}), so it cannot judge the workbook; name another family with "
                "--judge"
            )
        p = packet(store, row, file, on=on, gate=gate)
    text, dimensions = rubric()
    detail: dict[str, Any] = {
        "ticker": ticker,
        "run_id": int(row["id"]),
        "workbook_sha256": hashlib.sha256(read.body).hexdigest(),
        "as_stored": path is None or _as_stored(store, row, read),
        "builder_sha256": _builder(ticker),
        "judge_model": judge_model,
        "judge_independence": _independence(same_fam, wrote),
        "author_models": wrote,
        "author_known": bool(wrote),
        "rubric_sha256": _sha(text),
        "skill_sha256": _sha(loop.skill("dcf-judge")),
        "judged_on": on,
        "blocks": list(p.blocks) if gate else None,
        "scores": {},
        "questions": {},
        "findings": [],
        "accepted": [],
        "retried": [],
    }
    started = _now()
    held, reason, detail["retried"] = _judged(p, ask, (judge_model, *wrote), dimensions)
    detail |= held
    if reason is not None:
        code, words = reason
        detail |= {"result": "hold", "reason_code": code, "reason": words}
    elif same_fam:
        _, words = verdict(detail)
        detail |= {
            "result": "review_note",
            "reason_code": "same_family_override",
            "reason": f"Reviewed by {judge_model} (not independently graded); {words}",
        }
    else:
        result, words = verdict(detail)
        detail |= {"result": result, "reason_code": None, "reason": words}
    return _save(store, JOB if gate else CALIBRATION, started, detail)


def grade_run(
    store: KernelStore,
    ticker: str,
    judge_model: str,
    ask: Ask,
    *,
    on: str,
    gate: bool = True,
    allow_same_family: bool = False,
) -> dict[str, Any]:
    """Judge the latest stored DCF run directly (no ``.xlsx`` export required)."""
    if not _full_id(judge_model):
        raise ValueError(
            f"{judge_model!r} is not a full model ID, so code cannot prove that the judge is not the "
            "author; name the version with --judge, for example claude-<family>-<version>"
        )
    ticker = kernel_ticker(ticker)
    row = dcf.latest(store, ticker)
    if row is None:
        raise dcf.DcfError(f"no DCF stored for {ticker}")
    wrote = authors(store, row)
    same_fam = _same_family(judge_model, wrote)
    if same_fam and not allow_same_family:
        raise ValueError(
            f"{judge_model} shares a model family with the author of this run ({', '.join(wrote)}), "
            "so it cannot judge the run; name another family with --judge"
        )
    p = packet_run(store, row, on=on, gate=gate)
    text, all_dims = rubric()
    has_history = isinstance(json.loads(row["detail_json"] or "{}").get("history"), dict)
    dimensions = tuple(d for d in all_dims if d != "historicals" or has_history)
    detail: dict[str, Any] = {
        "ticker": ticker,
        "run_id": int(row["id"]),
        "run_native": True,
        "workbook_sha256": None,
        "run_sha256": _sha(str(row["detail_json"] or "")),
        "as_stored": True,
        "builder_sha256": _builder(ticker),
        "judge_model": judge_model,
        "judge_independence": _independence(same_fam, wrote),
        "author_models": wrote,
        "author_known": bool(wrote),
        "rubric_sha256": _sha(text),
        "skill_sha256": _sha(loop.skill("dcf-judge")),
        "judged_on": on,
        "blocks": list(p.blocks) if gate else None,
        "scores": {},
        "questions": {},
        "findings": [],
        "accepted": [],
        "retried": [],
    }
    started = _now()
    held, reason, detail["retried"] = _judged(p, ask, (judge_model, *wrote), dimensions)
    detail |= held
    if reason is not None:
        code, words = reason
        detail |= {"result": "hold", "reason_code": code, "reason": words}
    elif same_fam:
        _, words = verdict(detail)
        detail |= {
            "result": "review_note",
            "reason_code": "same_family_override",
            "reason": f"Reviewed by {judge_model} (not independently graded); {words}",
        }
    else:
        result, words = verdict(detail)
        detail |= {"result": result, "reason_code": None, "reason": words}
    return _save(store, RUN_JOB if gate else CALIBRATION, started, detail)


def _judged(
    p: Packet, ask: Ask, models: Sequence[str], dimensions: Sequence[str]
) -> tuple[dict[str, Any], tuple[str, str] | None, list[str]]:
    """The proved reply, or the reason for a hold, and the faults of a first reply that failed."""
    if p.unresolved:
        words = f"no stored row for {', '.join(p.unresolved)}"
        return {}, ("unresolved_cite", words), []
    if len(p.text) > PACKET_CHARS:
        words = f"the packet has {len(p.text):,} characters; the limit is {PACKET_CHARS:,}"
        return {}, ("packet_too_long", words), []
    lower = p.text.lower()
    if any(marker in lower for name in models for marker in _model_markers(name)):
        return {}, ("packet_not_blind", "the packet names the judge or the author model"), []
    first = asked = prompt(p)
    earlier: list[str] = []
    for attempt in (1, 2):
        try:
            reply = ask(asked)
        except llm.LLMError as error:
            return {}, ("judge_failed", f"the judge call failed: {error.reason}"), earlier
        held, faults = parse(p, reply, dimensions)
        if not faults:
            return held, None, earlier
        if attempt == 1:
            earlier, asked = faults, _again(first, reply, faults)
    return {}, ("judge_degraded", f"two replies were not valid: {'; '.join(faults)}"), earlier


def accept_p1(
    store: KernelStore, ticker: str, number: int, reason: str, *, on: str, job: str = JOB
) -> dict[str, Any]:
    """The owner accepts one P1 of the grade in force. A new row keeps the finding and the reason."""
    ticker, reason = kernel_ticker(ticker), " ".join(reason.split())
    held = standing(store, ticker, job=job)
    if held is None:
        raise dcf.DcfError(f"no DCF workbook grade is stored for {ticker}")
    if not held.valid or held.detail["result"] in {"hold", "review_note"}:
        raise dcf.DcfError(f"{ticker}: there is no grade in force to accept a finding of")
    findings = cast(list[dict[str, Any]], held.detail["findings"])
    if not 1 <= number <= len(findings):
        raise dcf.DcfError(
            f"{ticker}: the grade has {len(findings)} finding(s), not number {number}"
        )
    severity = findings[number - 1]["severity"]
    if severity != "P1":
        what = "a P0 can never be accepted" if severity == "P0" else "a P2 needs no acceptance"
        raise dcf.DcfError(f"finding {number} is a {severity}: {what}")
    if not reason:
        raise dcf.DcfError("an accepted P1 needs a reason")
    accepted = cast(list[dict[str, Any]], held.detail["accepted"])
    if any(a["finding"] == number for a in accepted):
        raise dcf.DcfError(f"finding {number} is already accepted")
    detail = held.detail | {
        "accepted": [*accepted, {"finding": number, "reason": reason, "on": on}],
        "accepted_from": held.id,
    }
    result, words = verdict(detail)
    return _save(store, job, _now(), detail | {"result": result, "reason": words})
