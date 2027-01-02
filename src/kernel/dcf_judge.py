"""``kernel eval dcf``: run-native blind DCF judge against ``evals/rubrics/dcf_workbook.md``.

The judge sees the stored DCF run's inputs, outputs, paid-out Exit IRRs, historical columns,
assumption rationale, source reasons/missing-fact notes, cited stored rows, and peer/market
context — never which model wrote the assumptions or an earlier grade. Code verifies each
finding against the packet, asks once more if a finding fails verification, and decides
``cleared``, ``not_cleared``, ``review_note``, or ``hold``. The result is stored as a ``runs``
row (job ``dcf_run_grade``).
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

from kernel import (
    dcf,
    dcf_check,
    dcf_exit,
    dcf_readiness,
    dcf_view_check,
    judge,
    loop,
    modeleval,
    thesis,
    valuation,
)
from kernel.issuers import kernel_ticker
from kernel.judge import Ask, is_number
from kernel.store import KernelStore

JOB = "dcf_workbook_grade"  # legacy read-only job name kept for historical DB rows
RUN_JOB = "dcf_run_grade"
PRESENTATION_JOB = "dcf_presentation_grade"
LAYOUT_VERSION = 3  # 3: include review_reasons/diagnostics, allow verified packet ref_lines in cell
RUBRIC = Path(__file__).resolve().parent / "evals" / "rubrics" / "dcf_workbook.md"
PRESENTATION_RUBRIC = Path(__file__).resolve().parent / "evals" / "rubrics" / "dcf_presentation.md"
STATIC_CSS = Path(__file__).resolve().parent / "static" / "app.css"
PASS_MARK = judge.PASS_MARK
PACKET_CHARS = 600_000  # a longer packet is a hold: it is never cut
FACT_ROWS = (
    "A stored fact [f:...] is a reported and admitted figure of this company, in the currency of "
    "its unit, from the SEC company facts file, and its value is as the source states it, unless "
    "its row says otherwise. A us-gaap label is on the GAAP basis."
)
SEC_FACTS = "sec_companyfacts_snapshot"
MEASURED = ("trend", "method", "as_of", "months", "low", "median", "high", "low_on", "high_on")
MEASURED += ("first_month", "last_month", "used", "missing")
SEVERITIES = judge.SEVERITIES
QUESTIONS = ("largest_judgment", "missing_peer", "notes_match")
_CITE = judge.CITE_RE
_RUN = re.compile(r"\[s:(\d+)\]")
NO_AUTHOR = "the author of the assumptions is not recorded"


def rubric() -> tuple[str, float, dict[str, float]]:
    """The valuation logic rubric text, pass threshold, and facet weights."""
    return judge.weighted_rubric(RUBRIC)


def presentation_rubric() -> tuple[str, float, dict[str, float]]:
    """The DCF presentation rubric text, pass threshold, and facet weights."""
    return judge.weighted_rubric(PRESENTATION_RUBRIC)


def _sha(text: str) -> str:
    return judge.sha256_text(text)


# --- the packet ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Packet:
    text: str
    refs: frozenset[str]  # every cite the judge can use as evidence
    unresolved: tuple[str, ...]  # cites of the run that no stored row answers
    blocks: tuple[str, ...]
    run_fields: Mapping[str, str] = field(default_factory=lambda: dict[str, str]())
    ref_lines: Mapping[str, str] = field(default_factory=lambda: dict[str, str]())
    escalations: tuple[str, ...] = ()


@dataclass
class _Paper:
    """The lines of a packet, with a number for each one that has no cite of its own."""

    lines: list[str] = field(default_factory=list[str])
    refs: set[str] = field(default_factory=set[str])
    ref_lines: dict[str, str] = field(default_factory=dict[str, str])
    count: int = 0

    def head(self, text: str) -> None:
        self.lines += ["", f"## {text}"]

    def say(self, text: str) -> None:
        self.lines.append(text)

    def fact(self, held: object) -> None:
        self.count += 1
        self.refs.add(ref := f"[e:{self.count}]")
        body = held if isinstance(held, str) else _json(held)
        self.ref_lines[ref] = body
        self.say(f"{ref} {body}")

    def row(self, cite: str, held: Mapping[str, Any]) -> None:
        self.refs.add(cite)
        body = _json(held)
        self.ref_lines[cite] = body
        self.say(f"{cite} {body}")


def _json(held: object) -> str:
    return json.dumps(held, ensure_ascii=False, default=str)


def _some(held: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in held.items() if v not in (None, "", "{}")}


def _text(value: Any) -> str:
    """A value on one line, as the packet shows it."""
    if isinstance(value, dt.datetime):
        return value.date().isoformat() if value.time() == dt.time() else value.isoformat(" ")
    if is_number(value):
        return format(value, ".10g")
    return " ".join(str(value).split())


def _rounded(value: Any) -> Any:
    """Computed figures to four decimals, at any depth, so that a packet cell stays short."""
    if isinstance(value, float):
        return round(value, 4)
    if isinstance(value, (list, tuple)):
        return [_rounded(item) for item in cast(Sequence[Any], value)]
    if isinstance(value, dict):
        return {k: _rounded(v) for k, v in cast(dict[str, Any], value).items()}
    return value


def _sanitize_meta(value: Any) -> Any:
    """Recursively strip any model names from carried metadata (source.reasons / missing_facts)."""
    if isinstance(value, str):
        return judge.strip_models(value)
    if isinstance(value, list):
        return [_sanitize_meta(item) for item in cast(list[Any], value)]
    if isinstance(value, dict):
        return {str(k): _sanitize_meta(v) for k, v in cast(dict[str, Any], value).items()}
    return value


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


def _emit_history(p: _Paper, hist: Mapping[str, Any], *, fields: dict[str, str] | None) -> None:
    """Compact historicals section printed once (drops ytd/prior_ytd internal slots)."""
    p.head("Historical record (tiers, definitions, breaks)")
    cols = cast(list[str], hist.get("columns") or [])
    p.fact(
        {
            "columns": cols,
            "breaks": hist.get("breaks") or [],
            "warnings": hist.get("warnings") or [],
        }
    )
    if fields is not None:
        fields["run:history:columns"] = _json(cols)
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
            for col_name, cell_val in shown_cells.items():
                fields[f"{addr}:{col_name}"] = _json(cell_val)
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
        scenarios = cast(dict[str, Any], detail["scenarios"])
        fields["run:scenarios"] = _json(scenarios)
        for case_key, case_val in sorted(scenarios.items()):
            emit(f"run:scenarios:{case_key}", case_val)

    exits = dict(cast(dict[str, Any], outputs.get("exit") or {}))
    base = cast(dict[str, Any], exits.get("base") or {})
    engine = detail.get("engine")
    incomplete = {h for h in ("5", "10") if "implied_exit_pe" not in (base.get(h) or {})}
    if engine in ("fcff", "platform_fcfe") and incomplete:
        # Older runs may have forecasts but no complete paid-out base comparison.
        rows = cast(list[dict[str, Any]], outputs.get("rows") or [])
        wacc = outputs.get("wacc")
        if engine == "fcff" and is_number(wacc):
            computed = dcf_exit.paid_out_fcff(inputs, rows, float(wacc))
        elif engine == "platform_fcfe":
            computed = dcf_exit.paid_out_fcfe(inputs, rows)
        else:
            computed = {}
        if computed:
            exits["base"] = base | {h: entry for h, entry in computed.items() if h in incomplete}
    if exits:
        p.head("Exit returns (paid_out, constant shares)")
        for case, horizons in sorted(exits.items()):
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

    if isinstance(detail.get("quotes"), list) and detail["quotes"]:
        p.head("Cited management quotes")
        for idx, quote_entry in enumerate(cast(list[Any], detail["quotes"])):
            emit(f"run:quotes:{idx}", quote_entry)

    # Include assumption prose/records without exposing model or build log
    ap = cast(dict[str, Any], source.get("assumption_pass") or {})
    if ap:
        p.head("Assumption rationale")
        prose = cast(dict[str, Any], ap.get("prose") or {})
        for k in ("narrative", "reasoning", "consensus_comparison", "main_risks"):
            val = prose.get(k) or ap.get(k)
            if val:
                emit(f"run:assumption:{k}", val)
        if isinstance(ap.get("review_reasons"), dict) and ap["review_reasons"]:
            emit("run:assumption:review_reasons", ap["review_reasons"])
        if isinstance(ap.get("diagnostics"), dict) and ap["diagnostics"]:
            emit("run:assumption:diagnostics", ap["diagnostics"])
        if isinstance(ap.get("facts_summary"), dict) and ap["facts_summary"]:
            emit("run:assumption:facts_summary", _rounded(ap["facts_summary"]))
        if isinstance(ap.get("owner_conflicts"), dict) and ap["owner_conflicts"]:
            emit("run:assumption:owner_conflicts", ap["owner_conflicts"])
        audit = cast(dict[str, Any], ap.get("audit") or {})
        if isinstance(audit.get("revision_reason"), str) and audit["revision_reason"].strip():
            emit("run:assumption:revision_reason", audit["revision_reason"].strip())
        why = ap.get("why")
        if isinstance(why, dict):
            for fld, rec in sorted(cast(dict[str, Any], why).items()):
                emit(f"run:assumption:why:{fld}", rec)

    # Carried input provenance, reasons, and missing-fact disclosures (model names stripped)
    raw_reasons = source.get("reasons")
    raw_missing = source.get("missing_facts")
    price_cite = detail.get("price_cite") or source.get("price_cite")
    if raw_reasons or raw_missing or price_cite:
        p.head("Input sources and notes")
        if price_cite:
            emit("run:source:price_cite", _sanitize_meta(price_cite))
        if isinstance(raw_reasons, dict) and raw_reasons:
            clean_reasons = cast(dict[str, Any], _sanitize_meta(raw_reasons))
            fields["run:source:reasons"] = _json(clean_reasons)
            for rk, rv in sorted(clean_reasons.items()):
                emit(f"run:source:reason:{rk}", rv)
        elif raw_reasons:
            emit("run:source:reasons", _sanitize_meta(raw_reasons))
        if isinstance(raw_missing, dict) and raw_missing:
            clean_missing = cast(dict[str, Any], _sanitize_meta(raw_missing))
            fields["run:source:missing_facts"] = _json(clean_missing)
            for mk, mv in sorted(clean_missing.items()):
                emit(f"run:source:missing_facts:{mk}", mv)
        elif raw_missing:
            emit("run:source:missing_facts", _sanitize_meta(raw_missing))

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
    escalations: tuple[str, ...] = ()
    if gate:
        report = dcf_check.check_run(store, row, on=on)
        blocks = tuple(str(f) for f in report.blocks)
        escalations = tuple(
            str(f) for f in cast(Sequence[Any], getattr(report, "escalations", None) or ())
        )
        # W2/W3 are cross-artifact brief-to-DCF checks owned by cohesion (C1/C3), never
        # single-run DCF defects.
        shown_findings = [f for f in report.findings if f.id not in {"W2", "W3"}]
        p.head("Results of the gate (facts from code)")
        if shown_findings:
            for found in shown_findings:
                p.fact(str(found))
        else:
            p.say("Gate ran: no findings.")
    return Packet(
        "\n".join(p.lines),
        frozenset(p.refs),
        tuple(missing),
        blocks,
        fields,
        p.ref_lines,
        escalations,
    )


def _call_turns(store: KernelStore, ticker: str) -> list[str]:
    """Recent earnings-call speaker turns used to verify verbatim side-panel quotes."""
    iid = store.issuer_id(ticker)
    if iid is None:
        return []
    calls = sorted(
        store.documents(issuer_id=iid, kinds=["ir_transcript", "earnings_call_transcript"]),
        key=lambda d: (str(d["period_end"] or ""), int(d["id"])),
        reverse=True,
    )
    out: list[str] = []
    for doc in calls[:2]:
        for passage in store.passages(document_id=int(doc["id"])):
            speaker = str(passage["speaker"] or "").strip()
            text = " ".join(str(passage["text"] or "").split())
            if (
                speaker
                and len(text) >= 70
                and speaker.lower() not in ("operator", "conference operator")
            ):
                out.append(text)
    return out


_ROW_TOPICS: dict[str, str] = {
    "customers_m": "customers",
    "arpac": "customers",
    "credit_book": "credit",
    "revenue": "revenue",
    "revenue_growth": "revenue",
    "seg_a": "commerce",
    "gross_profit": "gross_profit",
    "gross_margin": "gross_profit",
    "sales_marketing": "sales_marketing",
    "research_dev": "research_development",
    "general_admin": "ebit",
    "credit_losses": "credit",
    "ebit": "ebit",
    "ebit_margin": "ebit",
    "da": "capex",
    "capex": "capex",
    "sbc": "ebit",
    "net_income": "net_income",
    "net_margin": "net_income",
    "fcfe": "exit",
    "owner_fcf": "exit",
}


def packet_presentation(
    store: KernelStore,
    row: sqlite3.Row,
    *,
    on: str,
    gate: bool = True,
    judge_model: str | None = None,
) -> Packet:
    """Blind judge packet for DCF page presentation and UX (rendered workspace + notes + checks)."""
    from kernel import dcf_workspace

    ticker = kernel_ticker(str(row["ticker"]))
    detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
    strip_list = [*authors(store, row), *([judge_model] if judge_model else [])]
    html = dcf_workspace.workspace_html(store, ticker, row, detail)
    css = STATIC_CSS.read_text("utf-8") if STATIC_CSS.is_file() else ""
    raw_view = dcf_view_check.read(html)
    turns = _call_turns(store, ticker) if gate else []
    rendered_topics = {
        _ROW_TOPICS[k.removeprefix("view:row:")]
        for k in raw_view
        if k.startswith("view:row:") and k.removeprefix("view:row:") in _ROW_TOPICS
    }
    topic_keywords = {
        kw
        for topic in rendered_topics
        for kw in dcf_workspace._TOPIC_KEYWORDS.get(topic, ())  # pyright: ignore[reportPrivateUsage]
    }
    expect_quotes = bool(
        turns
        and topic_keywords
        and any(
            re.search(rf"\b{re.escape(kw)}\b", turn, re.IGNORECASE)
            for turn in turns
            for kw in topic_keywords
        )
    )
    inputs = cast(dict[str, Any], detail.get("inputs") or {})
    outputs = cast(dict[str, Any], detail.get("outputs") or {})
    exit_base = dcf_workspace._ensure_exit_base(  # pyright: ignore[reportPrivateUsage]
        str(detail.get("engine") or ""), inputs, outputs
    )
    optional_kpis: list[str] = []
    for horizon, label in (("5", "Year-5 Exit IRR"), ("10", "Year-10 Exit IRR")):
        entry = cast(dict[str, Any], exit_base.get(horizon) or exit_base.get(int(horizon)) or {})
        if (horizon == "5" and not entry) or entry.get("irr_reason"):
            optional_kpis.append(label)
    blocks = (
        dcf_view_check.faults(
            html,
            css,
            run_id=int(row["id"]),
            turns=turns,
            expect_quotes=expect_quotes,
            optional_kpis=optional_kpis,
        )
        if gate
        else ()
    )

    fields: dict[str, str] = {}
    p = _Paper()
    p.say(f"Company: {ticker}. Date of this review: {on}. Engine: {detail.get('engine')}.")

    def emit(addr: str, val: str) -> None:
        cleaned = judge.strip_models(val, strip_list)
        fields[addr] = cleaned
        p.say(f"{addr}: {cleaned}")

    page_items = [(k, v) for k, v in raw_view.items() if not k.startswith("view:panel:")]
    panel_items = [(k, v) for k, v in raw_view.items() if k.startswith("view:panel:")]
    if page_items:
        p.head("Default page view")
        for addr, val in page_items:
            emit(addr, val)
    if panel_items:
        p.head("Side panels")
        for addr, val in panel_items:
            emit(addr, val)

    source = cast(dict[str, Any], detail.get("source") or {})
    ap = cast(dict[str, Any], source.get("assumption_pass") or {})
    prose = cast(dict[str, Any], ap.get("prose") or {})
    notes: list[tuple[str, str]] = []
    for k in ("narrative", "reasoning", "consensus_comparison", "main_risks"):
        val = prose.get(k) or ap.get(k)
        if isinstance(val, str) and val.strip():
            notes.append((f"view:note:{k}", _text(val)))
    if isinstance(ap.get("review_reasons"), dict) and ap["review_reasons"]:
        notes.append(("view:note:review_reasons", _json(ap["review_reasons"])))
    if notes:
        p.head("Assumption notes")
        for addr, val in notes:
            emit(addr, val)

    if gate:
        p.head("Automated page checks (facts from code)")
        if blocks:
            for fault in blocks:
                p.fact(fault)
        else:
            p.say("Page checks passed: no faults.")

    return Packet(
        "\n".join(p.lines),
        frozenset(p.refs | set(fields)),
        (),
        blocks,
        fields,
        p.ref_lines,
    )


# --- the reply -------------------------------------------------------------------------------


def _quoted_text(text: str, quote: str) -> bool:
    said = _text(quote)
    if said == text:
        return True
    edge = r"(?<![\w])(?<!\d[.,])" if said[:1].isalnum() else ""
    tail = r"(?!\w)(?![.,]\d)" if said[-1:].isalnum() else ""
    return len(said) >= 3 and bool(re.search(edge + re.escape(said) + tail, text))


def _fault(p: Packet, found: Any, dimensions: Sequence[str], *, prefix: str = "run:") -> str | None:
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
    is_ref_line = False
    if addr in p.run_fields:
        target_text = p.run_fields[addr]
    elif addr in p.ref_lines:
        target_text = p.ref_lines[addr]
        is_ref_line = True
    else:
        return (
            f"names {x['cell']!r}, which is not a {prefix}... field or cite line in the packet "
            f"(prefer a {prefix}... key in cell and put cites in evidence)"
        )
    if not _quoted_text(target_text, str(x["quote"])):
        return f"quotes {str(x['quote'])!r}, which {addr} does not contain"
    proof = x.get("evidence")
    if not isinstance(proof, list) or not proof:
        return "has no evidence"
    tokens: list[str] = []
    for item in cast(list[Any], proof):
        token = str(item).strip()
        if token not in p.refs and token not in p.run_fields:
            return f"gives the evidence {item!r}, which is no cite or field of the packet"
        tokens.append(token)
    if is_ref_line and all(t == addr for t in tokens):
        return (
            f"cites only {addr!r} as evidence for itself; when cell is a cite line, evidence "
            "must include at least one run:... field or another packet cite"
        )
    return None


def parse(p: Packet, text: str, dimensions: Sequence[str]) -> tuple[dict[str, Any], list[str]]:
    """The scores, answers and findings of a reply, and every fault in it. Nothing else that the
    judge says is kept, so a verdict in its words has no effect."""
    reply = judge.parse_json(text)
    if reply is None:
        return {}, ["The reply is not one JSON object"]
    scores, faults = judge.validate_facets(reply.get("scores"), dimensions)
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
        "scores": scores,
        "questions": {k: str(answers[k]).strip() for k in QUESTIONS},
        "findings": [
            {k: str(x[k]).strip() for k in kept} | {"evidence": [str(e) for e in x["evidence"]]}
            for x in cast(list[dict[str, Any]], findings)
        ],
    }, []


def parse_presentation(
    p: Packet, text: str, facets: Sequence[str]
) -> tuple[dict[str, Any], list[str]]:
    """Parse and verify a DCF presentation judge reply (0-1 weighted facets + view:... findings)."""
    reply = judge.parse_json(text)
    if reply is None:
        return {}, ["The reply is not one JSON object"]
    scores, faults = judge.validate_facets(reply.get("scores"), facets)
    listed: Any = reply.get("findings")
    if not isinstance(listed, list):
        return {}, [*faults, "findings is not a list"]
    findings = cast(list[Any], listed)
    for n, found in enumerate(findings, 1):
        if why := _fault(p, found, facets, prefix="view:"):
            faults.append(f"Finding {n} {why}")
    if faults:
        return {}, faults
    kept = ("cell", "quote", "severity", "dimension", "defect", "effect")
    return {
        "scores": scores,
        "findings": [
            {k: str(x[k]).strip() for k in kept} | {"evidence": [str(e) for e in x["evidence"]]}
            for x in cast(list[dict[str, Any]], findings)
        ],
    }, []


def prompt(p: Packet) -> str:
    return f"{loop.skill('dcf-judge')}\n\n{rubric()[0]}\n\n# Packet\n\n{p.text}\n"


def prompt_presentation(p: Packet) -> str:
    return f"{presentation_rubric()[0]}\n\n# Packet\n\n{p.text}\n"


def _again(first: str, reply: str, faults: Sequence[str]) -> str:
    listed = "\n".join(f"- {f}" for f in faults)
    return (
        f"{first}\n# Your last reply\n\n{reply}\n\n# Faults that code found in it\n\n{listed}\n\n"
        "Return the full JSON object again. Correct each fault from the packet, or remove a "
        "finding that the packet does not support. Change nothing else.\n"
    )


def open_findings(detail: Mapping[str, Any]) -> list[tuple[int, dict[str, Any]]]:
    """The P0 and P1 findings that count against the DCF run, with their numbers. A P1 that the
    owner accepted does not; a P0 always does."""
    held = cast(list[dict[str, Any]], detail.get("accepted") or [])
    accepted = {int(a["finding"]) for a in held}
    return [
        (n, f)
        for n, f in enumerate(cast(list[dict[str, Any]], detail.get("findings") or []), 1)
        if f["severity"] == "P0" or (f["severity"] == "P1" and n not in accepted)
    ]


def verdict(detail: Mapping[str, Any]) -> tuple[str, str]:
    """``cleared`` or ``not_cleared``, from the scores, findings, blocks, and escalations alone.
    Supports both weighted 0-1 grades and legacy 1-5 grades stored prior to the weighted rubric."""
    why: list[str] = []
    if blocks := detail.get("blocks"):
        why.append(f"the gate has {len(blocks)} block(s)")
    if escalations := detail.get("escalations"):
        why.append(f"the gate has {len(escalations)} unresolved escalation(s)")
    found = [f["severity"] for _, f in open_findings(detail)]
    why += [f"{found.count(s)} open {s}" for s in SEVERITIES if s in found]
    why += judge.score_faults(detail)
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


def _pass_models(done: Mapping[str, Any]) -> list[str]:
    """All author models recorded on one ``assumption_pass`` (top-level plus ``audit.passes``)."""
    models: list[str] = []
    if name := done.get("model"):
        models.append(str(name))
    audit = done.get("audit")
    if isinstance(audit, dict):
        passes = cast(dict[str, Any], audit).get("passes")
        if isinstance(passes, dict):
            for entry in cast(dict[str, Any], passes).values():
                if isinstance(entry, dict) and (m := cast(dict[str, Any], entry).get("model")):
                    models.append(str(m))
    return models


def authors(store: KernelStore, row: sqlite3.Row) -> list[str]:
    """The model(s) that authored the current run's assumptions.

    Walks lineage newest-first through price refreshes and owner edits, unions ``audit.passes``
    (``pass1``/``pass2``/``repair``) on the latest ``assumption_pass``, and breaks immediately
    once that pass is found so superseded earlier-quarter passes do not deadlock cross-family
    grading between Gemini and Claude.
    """
    found: list[str] = []
    for made in _lineage(store, row):
        at: Any = _source(made)
        while isinstance(at, dict):  # a price refresh keeps the source of its inputs inside its own
            source = cast(dict[str, Any], at)
            done: Any = source.get("assumption_pass")
            if isinstance(done, dict):
                found.extend(_pass_models(cast(dict[str, Any], done)))
                if found:
                    break
            at = source.get("inputs_from")
        if found:
            break
    return list(dict.fromkeys(found))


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


def standing(store: KernelStore, ticker: str, *, job: str | None = None) -> Standing | None:
    """The latest stored grade (run-native, or legacy workbook grade when ``job`` is omitted)."""
    ticker = kernel_ticker(ticker)
    jobs = (job,) if job is not None else (RUN_JOB, JOB)
    held: list[tuple[int, dict[str, Any]]] = []
    for j in jobs:
        for r in store.runs(j):
            if r["status"] == judge.QUEUED:
                continue
            d = cast(dict[str, Any], json.loads(r["detail_json"] or "{}"))
            if d.get("ticker") == ticker and "result" in d:
                held.append((int(r["id"]), d))
    held.sort(key=lambda item: item[0])
    latest = dcf.latest(store, ticker)
    if not held or latest is None:
        return None
    newest = _stands(store, ticker, latest, *held[-1])
    if newest.result not in {"hold", "review_note"} and newest.detail.get("as_stored", True):
        return newest
    for number, detail in reversed(held[:-1]):
        if detail["result"] not in {"hold", "review_note"} and detail.get("as_stored", True):
            return replace(newest, earlier=_stands(store, ticker, latest, number, detail))
    return newest


def run_standing(store: KernelStore, ticker: str) -> Standing | None:
    """The latest stored run-native grade."""
    return standing(store, ticker, job=RUN_JOB)


def presentation_standing(store: KernelStore, ticker: str) -> Standing | None:
    """The latest stored DCF presentation/UX grade (separate from logic grades)."""
    return standing(store, ticker, job=PRESENTATION_JOB)


def is_cleared(store: KernelStore, ticker: str) -> bool:
    """Whether the latest DCF has a valid independent ``cleared`` grade."""
    held = standing(store, ticker)
    return held is not None and held.valid and held.result == "cleared"


def is_run_cleared(store: KernelStore, ticker: str, run_id: int) -> bool:
    """Whether the specific DCF run ``run_id`` has a valid independent ``cleared`` grade
    (directly on ``run_id`` or on an ancestor connected solely by ``price_refresh``)."""
    ticker = kernel_ticker(ticker)
    rows = store.series_by_id([run_id])
    target = rows[0] if rows and rows[0]["kind"] == "dcf" else None
    if target is None:
        return False
    valid_run_ids: set[int] = set()
    for made in _lineage(store, target):
        valid_run_ids.add(int(made["id"]))
        if _source(made).get("kind") != "price_refresh":
            break
    builder = _builder(ticker)
    held: list[tuple[int, dict[str, Any]]] = []
    for j in (RUN_JOB, JOB):
        for r in store.runs(j):
            if r["status"] == judge.QUEUED:
                continue
            d = cast(dict[str, Any], json.loads(r["detail_json"] or "{}"))
            if (
                d.get("ticker") == ticker
                and d.get("as_stored", True)
                and d.get("builder_sha256") == builder
                and d.get("run_id") is not None
                and int(d["run_id"]) in valid_run_ids
                and d.get("result") in {"cleared", "not_cleared"}
            ):
                held.append((int(r["id"]), d))
    if not held:
        return False
    held.sort(key=lambda item: item[0])
    return held[-1][1].get("result") == "cleared"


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


def _record_grade(
    store: KernelStore, job: str, started: str, detail: dict[str, Any]
) -> dict[str, Any]:
    row = {
        "job": job,
        "started_at": started,
        "status": "failed" if detail["result"] == "hold" else "ok",
        "reason_code": detail["reason_code"],
    }
    return {"id": judge.record(store, row, detail), **detail}


def _independence(same_fam: bool, wrote: Sequence[str]) -> str:
    if not wrote:
        return judge.UNKNOWN_AUTHOR
    return "same_family_override" if same_fam else modeleval.CROSS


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
    if not judge.full_model_id(judge_model):
        raise ValueError(
            f"{judge_model!r} is not a full model ID, so code cannot prove that the judge is not the "
            "author; name the version with --judge, for example claude-<family>-<version>"
        )
    ticker = kernel_ticker(ticker)
    row = dcf.latest(store, ticker)
    if row is None:
        raise dcf.DcfError(f"no DCF stored for {ticker}")
    wrote = authors(store, row)
    same_fam = judge.same_family(judge_model, wrote)
    if same_fam and not allow_same_family:
        raise ValueError(
            f"{judge_model} shares a model family with the author of this run ({', '.join(wrote)}), "
            "so it cannot judge the run; name another family with --judge"
        )
    p = packet_run(store, row, on=on, gate=gate)
    text, threshold, weights = rubric()
    facets = tuple(weights)
    detail: dict[str, Any] = {
        "ticker": ticker,
        "run_id": int(row["id"]),
        "run_native": True,
        "rubric_version": judge.WEIGHTED_RUBRIC,
        "pass_threshold": threshold,
        "weights": dict(weights),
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
        "escalations": list(p.escalations) if gate else None,
        "scores": {},
        "weighted_score": None,
        "questions": {},
        "findings": [],
        "accepted": [],
        "retried": [],
    }
    started = judge.utc_now()
    if p.escalations and not p.blocks:
        detail |= {
            "result": "not_cleared",
            "reason_code": "gate_escalated",
            "reason": f"the gate has {len(p.escalations)} unresolved escalation(s)",
        }
        return _record_grade(store, RUN_JOB, started, detail)
    run = judge.run_blind_judge(
        packet_text=p.text,
        packet_limit=PACKET_CHARS,
        models=(judge_model, *wrote),
        prompt_text=prompt(p),
        ask=ask,
        parse_reply=lambda reply: parse(p, reply, facets),
        retry_prompt=_again,
        tier1_blocks=p.blocks,
        unresolved=p.unresolved,
        scan_any_model=False,
        store=store,
        job=RUN_JOB,
        queue_detail=detail | {"result": "hold"},
    )
    if run.queued is not None:
        return run.queued
    detail["retried"] = run.retried
    if run.answered_model:
        detail["judge_model"] = run.answered_model
        if run.fallback_from or run.answered_model != judge_model:
            detail["judge_fallback_from"] = run.fallback_from or judge_model
    effective_model = str(detail["judge_model"])
    effective_same_fam = same_fam or (
        run.answered_model is not None and judge.same_family(run.answered_model, wrote)
    )
    detail["judge_independence"] = _independence(effective_same_fam, wrote)
    if run.hold_reason is not None:
        code, words = run.hold_reason
        if code == "tier1_blocked":
            detail |= {"result": "not_cleared", "reason_code": "gate_blocked", "reason": words}
        else:
            detail |= {"result": "hold", "reason_code": code, "reason": words}
        return _record_grade(store, RUN_JOB, started, detail)
    detail |= run.parsed
    detail["weighted_score"] = judge.weighted_score(
        cast(dict[str, float], run.parsed["scores"]), weights
    )
    if effective_same_fam:
        _, words = verdict(detail)
        detail |= {
            "result": "review_note",
            "reason_code": "same_family_override",
            "reason": f"Reviewed by {effective_model} (not independently graded); {words}",
        }
    else:
        result, words = verdict(detail)
        detail |= {"result": result, "reason_code": None, "reason": words}
    return _record_grade(store, RUN_JOB, started, detail)


def grade_presentation(
    store: KernelStore,
    ticker: str,
    judge_model: str,
    ask: Ask,
    *,
    on: str,
    gate: bool = True,
    allow_same_family: bool = False,
) -> dict[str, Any]:
    """Judge the rendered DCF workspace page on presentation/UX separately from valuation logic.

    Stored under ``PRESENTATION_JOB`` (``dcf_presentation_grade``) so presentation scores never
    conflate with or clear ``dcf_run_grade``.
    """
    if not judge.full_model_id(judge_model):
        raise ValueError(
            f"{judge_model!r} is not a full model ID, so code cannot prove that the judge is not the "
            "author; name the version with --judge, for example claude-<family>-<version>"
        )
    ticker = kernel_ticker(ticker)
    row = dcf.latest(store, ticker)
    if row is None:
        raise dcf.DcfError(f"no DCF stored for {ticker}")
    wrote = authors(store, row)
    same_fam = judge.same_family(judge_model, wrote)
    if same_fam and not allow_same_family:
        raise ValueError(
            f"{judge_model} shares a model family with the author of this run ({', '.join(wrote)}), "
            "so it cannot judge the run; name another family with --judge"
        )
    p = packet_presentation(store, row, on=on, gate=gate, judge_model=judge_model)
    text, threshold, weights = presentation_rubric()
    facets = tuple(weights)
    detail: dict[str, Any] = {
        "ticker": ticker,
        "run_id": int(row["id"]),
        "run_native": True,
        "rubric_version": judge.WEIGHTED_RUBRIC,
        "pass_threshold": threshold,
        "weights": dict(weights),
        "workbook_sha256": None,
        "run_sha256": _sha(str(row["detail_json"] or "")),
        "as_stored": True,
        "builder_sha256": _builder(ticker),
        "judge_model": judge_model,
        "judge_independence": _independence(same_fam, wrote),
        "author_models": wrote,
        "author_known": bool(wrote),
        "rubric_sha256": _sha(text),
        "judged_on": on,
        "blocks": list(p.blocks) if gate else None,
        "scores": {},
        "weighted_score": None,
        "findings": [],
        "accepted": [],
        "retried": [],
    }
    started = judge.utc_now()
    run = judge.run_blind_judge(
        packet_text=p.text,
        packet_limit=PACKET_CHARS,
        models=(judge_model, *wrote),
        prompt_text=prompt_presentation(p),
        ask=ask,
        parse_reply=lambda reply: parse_presentation(p, reply, facets),
        retry_prompt=_again,
        tier1_blocks=p.blocks,
        scan_any_model=False,
        store=store,
        job=PRESENTATION_JOB,
        queue_detail=detail | {"result": "hold"},
    )
    if run.queued is not None:
        return run.queued
    detail["retried"] = run.retried
    if run.answered_model:
        detail["judge_model"] = run.answered_model
        if run.fallback_from or run.answered_model != judge_model:
            detail["judge_fallback_from"] = run.fallback_from or judge_model
    effective_model = str(detail["judge_model"])
    effective_same_fam = same_fam or (
        run.answered_model is not None and judge.same_family(run.answered_model, wrote)
    )
    detail["judge_independence"] = _independence(effective_same_fam, wrote)
    if run.hold_reason is not None:
        code, words = run.hold_reason
        if code == "tier1_blocked":
            detail |= {"result": "not_cleared", "reason_code": "gate_blocked", "reason": words}
        else:
            detail |= {"result": "hold", "reason_code": code, "reason": words}
        return _record_grade(store, PRESENTATION_JOB, started, detail)
    detail |= run.parsed
    detail["weighted_score"] = judge.weighted_score(
        cast(dict[str, float], run.parsed["scores"]), weights
    )
    if effective_same_fam:
        _, words = verdict(detail)
        detail |= {
            "result": "review_note",
            "reason_code": "same_family_override",
            "reason": f"Reviewed by {effective_model} (not independently graded); {words}",
        }
    else:
        result, words = verdict(detail)
        detail |= {"result": result, "reason_code": None, "reason": words}
    return _record_grade(store, PRESENTATION_JOB, started, detail)


def accept_p1(
    store: KernelStore, ticker: str, number: int, reason: str, *, on: str, job: str | None = None
) -> dict[str, Any]:
    """The owner accepts one P1 of the grade in force. A new row keeps the finding and the reason."""
    ticker, reason = kernel_ticker(ticker), " ".join(reason.split())
    held = standing(store, ticker, job=job)
    if held is None:
        raise dcf.DcfError(f"no DCF grade is stored for {ticker}")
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
    save_job = job or (RUN_JOB if held.detail.get("run_native") else JOB)
    return _record_grade(
        store, save_job, judge.utc_now(), detail | {"result": result, "reason": words}
    )
