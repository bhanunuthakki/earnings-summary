"""The earnings loop (P4): sync sources, write due readouts through the gate, report coverage.

One run, for every portfolio issuer:

1. ``roster``/``portfolio.sync`` (tracker names and book weights), ``valuation.sync_market``
   (third-party prices and consensus), ``acquire.sec_filings`` (earnings releases from SEC 8-K and 6-K filings, arriving at
   SEC's acceptance time), ``acquire.sec_sync`` (kernel SEC facts), ``transcripts.sync``
   (the call transcript of each quarter with a release: issuer feed or page, else an
   aggregator page), ``insiders.sync`` (SEC Form 4), ``sweep.score_tone`` (one LLM tone
   score per call on file not yet scored, with the tone writer), ``call_kpis.run`` (one LLM call per
   call transcript not yet read, for issuers with call-only KPIs) and ``sweep.run`` (disclosure changes).
   Once a local day each (``daily``): ``risk.sync`` (closes, macro series, ETF P/E; legacy
   ``fetch_macro_series`` 05:35), ``portfolio.book_cma`` (realized book volatility, saved
   as a series and written to ``book_cma.json`` beside the database; legacy
   ``export_book_cma.py``), ``decisions.sync`` (unmatched material tracker fills recorded
   for explanation; no LLM), ``harness.sync`` (the log of model routes), ``risk.save_fits`` (each evaluation name's fit; legacy stage 0f),
   ``scale.scan`` (figures off their own history by a scale step, marked suspect; legacy
   stage 3), ``extract.resection_issuer`` (reports of the last 8 quarters split again when a
   newer section parser would split them differently), ``release_reread`` (kept releases
   read again when their reader changes), ``core_ratios`` (margins, capital
   intensity, stock pay, cash conversion and tax rate of the last 8 quarters), ``guards.record``
   (thesis guards that cannot fire on the last 8 quarters; in code) and ``dcf_after_print``
   (a name whose newest quarter was filed after its DCF run's basis is rebuilt, a new run; a
   model that cannot be rebuilt is named in the result for the owner's review).
   A pass takes the names with a readout missing first, so one cut short does not leave the
   same late names behind each time.
2. A period is due when it has a release or transcript and no readout built from the
   current evidence. What the evidence says is hashed (``readout_key``), so unchanged
   evidence never pays for a second readout.
3. The writer (an LLM) gets the readout skill, the bundle and the thesis rules. The body
   goes through ``artifact.save``. A refused body gets up to two revisions (``REVISIONS``),
   each with the failure list; a last refusal is recorded, never loosened. The same evidence
   is tried again a day later, three times in all (``store.refused``); then an ``ops:`` alert
   says it stopped.
   The quarter's slide deck is read once (``deck_notes``) just before its report is written,
   or after all reports when that report exists; its notes inform a new report and never
   cause one.

LLM calls skip the protected windows in ``kernel/schedule/registry.json``. The schedule
is ``kernel/schedule/counterread_loop.task.xml`` (every 4 hours from 01:20). Backup, doctor and the restore drill are
not loop work: ``kernel/schedule/run_kernel_backup.bat`` runs them daily at 02:40.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import html
import json
import os
import re
import time
from collections import Counter
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from importlib import resources
from itertools import islice
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

from kernel import (
    acquire,
    artifacts,
    calc,
    drivers,
    extract,
    facts,
    filings,
    guards,
    harness,
    insiders,
    ir_docs,
    issuers,
    llm,
    market,
    passages,
    portfolio,
    roster,
    sweep,
    thesis,
    transcripts,
    valuation,
)
from kernel.store import MAX_REFUSAL_RETRIES, KernelStore

KIND = "post_earnings_readout"
# 19: 18 plus deck notes with plain-English slide labels; 17: 16 plus deck notes; 15: 14 plus
# deck notes; 13: 11 plus deck notes; 12: 10 plus deck notes, named as slides
DECK_PROMPT_VERSION = "kernel-loop-readout@19"
# 18: plain-spoken voice, owner DCF in evidence, prose/absence checks; 16: later announcements;
# 14: fact tokens;
# 11: three lanes, estimates marked [e:] (a row of 2026-12-23 to 2026-12-25 under 11 is 10 plus deck
# notes); 10: operational prose, risk buffers, price-implied path, grounding rules; 9: valuation in
# evidence, Guided column
PROMPT_VERSION = "kernel-loop-readout@18"
SOURCE_KINDS = {
    "ir_transcript",
    "earnings_call_transcript",
    "ir_press_release",
    acquire.EARNINGS_KIND,
}
LINES = (
    "revenue",
    "gross_profit",
    "operating_income",
    "net_income",
    "eps_diluted",
    "net_cash_from_operating",
    "capital_expenditure",
    "cash_and_equivalents",
    "long_term_debt",
)
FORMULAS = (
    "revenue_yoy@1",
    "operating_income_yoy@1",
    "operating_margin@1",
    "free_cash_flow@1",
    "fcf_margin@1",
    "operating_cash_flow_yoy@1",
    "roe_ttm@1",
)
# Stored once a day by ``core_ratios``. They stay out of ``FORMULAS``: that list is readout
# evidence (``readout_key``), so a formula added there writes every readout again.
CORE_RATIOS = (
    "gross_margin@1",
    "net_margin@1",
    "capex_intensity@1",
    "sbc_pct_revenue@1",
    "ocf_to_net_income@1",
    "effective_tax_rate@1",
)
RATIO_PERIODS = 8
MAX_PASSAGE_CHARS = 120_000
MAX_REWRITES = 3  # readouts of one quarter saved in a day; more is a fault, not new evidence
REFUSED_ALERT = "ops:readout_refused"
UNPRICED = "the print date of this past quarter is not on file, so no price or consensus is shown"
Writer = Callable[[str, str], str]  # (prompt, ticker) -> Markdown body
PdfWriter = Callable[[str, str, Sequence[bytes]], str]  # (prompt, ticker, PDFs) -> text
DAILY = "daily_duties"
RELEASE_REREAD = "release_reread"
FAILED = frozenset({"failed", "refused", "parse_failed"})  # a pass's item that did not finish
FINISHED = frozenset({"saved", "reused", "kept", "extracted"})  # and one that did


# The two windows of ``protected``, as every refusal names them.
PT = ZoneInfo("America/Los_Angeles")
PROTECTED = "protected LLM window (03:55-05:05 PT every day; 19:55-23:35 PT on day 1 of the month)"


def _clock() -> dt.datetime:
    return dt.datetime.now(PT)


def now_pt() -> dt.datetime:
    """Current wall-clock time in ``America/Los_Angeles``."""
    now = _clock()
    return now.astimezone(PT) if now.tzinfo is not None else now.replace(tzinfo=PT)


def protected(now: dt.datetime | None = None) -> bool:
    """The morning pipeline hour and the first-of-month model-eval sweep, with margins (PT).
    A timezone-aware ``now`` is converted to ``America/Los_Angeles``; a naive ``now`` is read
    as Pacific Time; ``None`` reads ``now_pt()``."""
    if now is None:
        now = now_pt()
    elif now.tzinfo is not None:
        now = now.astimezone(PT)
    minutes = now.hour * 60 + now.minute
    if 3 * 60 + 55 <= minutes < 5 * 60 + 5:
        return True
    return now.day == 1 and 19 * 60 + 55 <= minutes < 23 * 60 + 35


def in_protected_window(
    now: dt.datetime | None = None, *, allow_eval_evening: bool = False
) -> bool:
    """Whether ``now`` (current PT time when omitted) falls in a protected window.
    Calls ``protected(pt)`` with one argument so test monkeypatches of ``loop.protected`` apply."""
    pt = now_pt() if now is None else (now.astimezone(PT) if now.tzinfo is not None else now)
    if not protected(pt):
        return False
    if allow_eval_evening:
        minutes = pt.hour * 60 + pt.minute
        if pt.day == 1 and 19 * 60 + 55 <= minutes < 23 * 60 + 35:
            return False
    return True


def quarter_before(period_end: str, months: int) -> str:
    return facts.months_back(period_end, months)


def priced_on(
    store: KernelStore, issuer_id: int, period_end: str, today: dt.date
) -> dt.date | None:
    """The day a readout's valuation is dated: ``today`` while no later quarter was on file then.
    For a past quarter, the day after its print, or None when no filing date is stored. The print
    is the first earnings filing with reported figures: preliminary results come in an earlier
    filing with none. When no filing has any, it is the first filing."""
    # A 52/53-week filer's other name for the same quarter end is not a later quarter.
    edge = (dt.date.fromisoformat(period_end) + dt.timedelta(days=20)).isoformat()
    documents = store.documents(issuer_id=issuer_id, kinds=sorted(SOURCE_KINDS))
    if not any(
        str(d["period_end"] or "")[:10] > edge
        and str(d["fetched_at"] or "")[:10] <= today.isoformat()
        for d in documents
    ):
        return today
    filed = {
        int(d["id"]): str(d["filed_at"])[:10]
        for d in documents
        if d["kind"] in extract.RELEASE_KINDS
        and d["filed_at"]
        and facts.same_quarter(str(d["period_end"] or ""), period_end)
    }
    if not filed:
        return None
    full = [day for i, day in filed.items() if store.has_reported_facts(i)]
    print_day = dt.date.fromisoformat(min(full or filed.values()))
    return min(today, print_day + dt.timedelta(days=1))


def evidence(
    store: KernelStore,
    ticker: str,
    period_end: str,
    *,
    as_of: dt.date | None = None,
    unpriced: bool = False,
    include_passages: bool = True,
) -> dict[str, Any]:
    """Everything a readout may cite, as cite ids with values. Pure reads plus calc.derive.
    Facts and rule verdicts use the issuer's own quarter ends (``fact_end``). The valuation is
    dated ``as_of`` (today when not given); ``unpriced`` states the gap in its place."""
    issuer_id = store.issuer_id(ticker)
    assert issuer_id is not None
    step = issuers.period_months(ticker)
    wanted = [period_end, quarter_before(period_end, step), quarter_before(period_end, 12)]
    periods = [facts.fact_end(store, issuer_id, end) for end in wanted]
    found = facts.get(store, ticker, [f"fin:{line}" for line in LINES], periods=periods)
    rows = [
        {
            "cite": f.cite,
            "metric": f.metric_key,
            "period_end": f.period_end,
            "period_type": f.period_type,
            "value": f.value,
            "unit": f.unit,
            "basis": f.basis,
            "agreement": f.agreement,
        }
        for f in found.facts
        if f.dims == "{}" and issuers.single_period(ticker, f.period_type, f.metric_key)
    ]
    by_period = {
        (f.period_end, f.period_type)
        for f in found.facts
        if f.dims == "{}"
        and f.period_type
        and issuers.single_period(ticker, f.period_type, f.metric_key)
    }
    for end, period_type in sorted(by_period):
        for formula_id in FORMULAS:
            got = calc.derive(store, ticker, formula_id, end, period_type)
            if not isinstance(got, calc.Failure):
                fact_id, derivation = got
                rows.append(
                    {
                        "cite": f"[f:{fact_id}]",
                        "metric": f"calc:{formula_id}",
                        "period_end": end,
                        "period_type": period_type,
                        "value": round(derivation.value, 4),
                        "unit": derivation.unit,
                        "formula": derivation.display,
                    }
                )
    texts: list[dict[str, Any]] = []
    used = 0
    sources: list[dict[str, Any]] = []
    for doc in store.period_documents(issuer_id, period_end):
        if doc["kind"] not in SOURCE_KINDS:
            continue
        sources.append(
            {
                "document_id": doc["id"],
                "kind": doc["kind"],
                "url": doc["url"],
                "period_end": doc["period_end"],
                "sha256": doc["sha256"],
                "fetched_at": doc["fetched_at"],
            }
        )
        if not include_passages:
            continue
        replaced = extract.replaced_tables(store, int(doc["id"]))
        for passage in passages.document(store, int(doc["id"])):
            if passage.passage_id in replaced:
                continue
            if used + len(passage.text) > MAX_PASSAGE_CHARS:
                break
            used += len(passage.text)
            texts.append(
                {
                    "cite": passage.cite,
                    "speaker": passage.speaker,
                    "kind": doc["kind"],
                    "text": passage.text,
                }
            )
    owner = thesis.require_if_checked(store, ticker, thesis.get(ticker))
    verdicts = {v.rule_id: v for v in thesis.check(store, ticker, periods[0], owner)}
    rules: list[dict[str, Any]] = []
    owned: list[thesis.Rule] = list(owner.rules.values()) if owner else []

    def judged(verdict: thesis.Verdict) -> dict[str, Any]:
        return {
            "cite": f"[t:{verdict.rule_id}]",
            "verdict": verdict.status,
            "reason": verdict.reason,
            "note": verdict.note,
            "quarters": [
                {
                    "cite": f"[f:{fact_id}]",
                    "period_end": end,
                    "period_type": kind,
                    "value": round(value, 4),
                    "unit": verdict.unit,
                }
                for end, kind, value, fact_id in verdict.quarters
            ],
        }

    for rule in owned:
        entry: dict[str, Any] = {
            "kpi": rule.kpi_name,
            "soft": rule.soft,
            "comparator": rule.comparator,
            "threshold": rule.threshold,
            "unit": rule.unit,
            "periods": rule.consecutive_periods,
            **judged(verdicts[rule.rule_id]),
        }
        excluded = verdicts.get(rule.rule_id + thesis.EX_ITEMS_BASIS)
        if excluded is not None:  # the owner wants both bases stated
            entry["excluding_one_time_items"] = judged(excluded)
        rules.append(entry)
    case = [judged(v) for v in verdicts.values() if v.rule_id.startswith(thesis.CASE)]
    from kernel import commitments  # commitments builds on this module

    bundle: dict[str, Any] = {
        "ticker": ticker,
        "period_end": period_end,
        "facts": rows,
        "passages": texts,
        "rules": rules,
        "case": case,
        "sources": sources,
        "thesis_sha256": owner.sha256 if owner else None,
    }
    claims = commitments.due(store, ticker, period_end)
    if claims:  # absent rather than empty, so an unchanged quarter keeps its input hash
        bundle["claims_due"] = claims
    changes = sweep.for_period(store, issuer_id, period_end)
    if changes:  # absent rather than empty, as claims_due
        bundle["disclosure_changes"] = changes
    from kernel import segments

    active_breaks = segments.breaks_overlapping(store, ticker, end=periods[0])
    if active_breaks:  # absent rather than empty, so an unchanged quarter keeps its input hash
        bundle["accounting_breaks"] = active_breaks
    if unpriced:
        return bundle | {"valuation_gaps": [f"valuation: {UNPRICED}"]}
    day = as_of or dt.date.today()
    if later := filings.later_announcements(store, issuer_id, period_end, day.isoformat()):
        bundle["later_announcements"] = later
    priced = valuation.compute(store, ticker, day)
    if priced.rows:
        bundle["valuation"] = priced.evidence()
    if priced.gaps:
        bundle["valuation_gaps"] = priced.gaps
    if model := drivers.owner_model(store, ticker, day.isoformat()):
        bundle["owner_dcf"] = drivers.owner_dcf_evidence(model)
    return bundle


def readout_evidence(
    store: KernelStore, ticker: str, period_end: str, today: dt.date
) -> tuple[dict[str, Any], dt.date | None]:
    """The evidence of a readout written ``today``, and the day it is priced (``priced_on``)."""
    issuer_id = store.issuer_id(ticker)
    assert issuer_id is not None
    day = priced_on(store, issuer_id, period_end, today)
    return evidence(store, ticker, period_end, as_of=day, unpriced=day is None), day


def _semantic_readout_payload(bundle: Mapping[str, Any]) -> dict[str, Any]:
    """What a readout's evidence says, without how it is stored: no fact, passage or document
    id, no fetch time and no ``agreement``. Left out: the valuation (it moves with every price),
    the open disclosure changes (dismissing one, or a peer's filing, moves them) and the later
    announcements (they inform a new readout and never cause one). A key
    added to ``evidence`` that must renew a readout belongs here too."""

    def ordered(rows: Iterable[object]) -> list[str]:
        return sorted({json.dumps(row, default=str) for row in rows})

    def judged(rule: Mapping[str, Any]) -> list[object]:
        quarters = [[q["period_end"], q["period_type"], q["value"]] for q in rule["quarters"]]
        return [rule["cite"], rule["verdict"], quarters]  # the cite holds the rule's own id

    fact_fields = ("metric", "period_end", "period_type", "value", "unit", "basis")
    claim_fields = ("metric", "about_quarter", "comparator", "low", "high", "outcome")
    return {
        "ticker": bundle["ticker"],
        "period_end": bundle["period_end"],
        "thesis_sha256": bundle["thesis_sha256"],
        "facts": ordered([f.get(k) for k in fact_fields] for f in bundle["facts"]),
        "passages": ordered(
            [p["kind"], hashlib.sha256(str(p["text"]).encode()).hexdigest()]
            for p in bundle["passages"]
        ),
        "rules": ordered(
            judged(rule)
            for entry in bundle["rules"]
            for rule in (entry, entry.get("excluding_one_time_items"))
            if rule
        ),
        "case": ordered(judged(line) for line in bundle["case"]),
        "sources": ordered(
            [s["kind"], s.get("period_end"), s.get("sha256")] for s in bundle["sources"]
        ),
        "claims_due": ordered(
            [c.get(k) for k in claim_fields] + ([c["basis"]] if c.get("basis") else [])
            for c in bundle.get("claims_due", ())
        ),
    }


def readout_key(bundle: Mapping[str, Any]) -> str:
    """The ``input_sha256`` of a readout: equal while its evidence says the same."""
    return artifacts.input_hash([json.dumps(_semantic_readout_payload(bundle), sort_keys=True)])


def _exact_key(bundle: Mapping[str, Any]) -> str:
    """The key readouts were saved under before ``readout_key``: the exact bundle, ids and all.
    A quarter whose stored evidence has not moved since keeps that readout."""
    left_out = {"valuation", "valuation_gaps", "later_announcements", "owner_dcf"}
    exact = {k: v for k, v in bundle.items() if k not in left_out}
    exact["sources"] = [
        {k: v for k, v in s.items() if k not in {"period_end", "sha256"}} for s in bundle["sources"]
    ]
    return artifacts.input_hash([json.dumps(exact, sort_keys=True, default=str)])


def skill(name: str = "readout") -> str:
    """A kernel skill's instructions, as the writer prompt carries them. An ``Include: <file>``
    line is replaced by that file of the skills folder (guidance several writers share)."""
    root = resources.files("kernel").joinpath("skills")
    text = root.joinpath(f"{name}/SKILL.md").read_text("utf-8")
    return re.sub(
        r"^Include: (\S+)$",
        lambda found: root.joinpath(found.group(1)).read_text("utf-8").strip(),
        text,
        flags=re.MULTILINE,
    )


def strip_frontmatter(text: str) -> str:
    """Drop optional leading YAML frontmatter and a single trailing newline."""
    cleaned = re.sub(r"\A---\r?\n.*?\r?\n---\r?\n+", "", text, count=1, flags=re.DOTALL)
    return cleaned.removesuffix("\n")


def skill_body(
    name: str, values: Mapping[str, str] | None = None, *, text: str | None = None
) -> str:
    """A kernel skill body (without frontmatter) with ``<<key>>`` tokens replaced verbatim.
    When ``text`` is given (e.g. a prompt comparison override), it replaces the file on disk."""
    rendered = strip_frontmatter(skill(name) if text is None else text)
    for key, value in (values or {}).items():
        rendered = rendered.replace(f"<<{key}>>", value)
    return rendered


def assembled(
    store: KernelStore,
    ticker: str,
    period_end: str,
    text: str,
    priced: str,
    *,
    as_of: dt.date | None = None,
) -> str:
    """The writer's text, still naming its model, with the code-written sections: the drivers
    table, then valuation. The table shows the DCF of ``as_of``, by default the day a readout of
    the quarter is priced."""
    ends = drivers.quarter_ends(store, ticker, period_end)
    table = drivers.section(store, ticker, ends, text, as_of=as_of)
    body = valuation.with_line(drivers.with_table(text, table), priced)
    return artifacts.Written(body, text.model) if isinstance(text, artifacts.Written) else body


DECK_RULE = (
    "The JSON's deck_notes are what the quarter's slide deck says and neither the call nor the "
    "release does, each checked against the slide. Use only those that change a judgment: put "
    "guidance and targets under What management said as management's claims, and a metric or a "
    "reporting change where it bears on the argument. Say that a figure comes from the slides, "
    "cite the note's own [p:] token, and use plain English rather than raw colon-prefixed table "
    "labels (copy a row label verbatim only if two rows on that slide share the same figure). "
    "Where a note and the call or the release differ, give both and say so. Never list the notes."
)


LATER_RULE = (
    "The JSON's later_announcements are what the company filed about events after the quarter "
    "(event_date), newest first. Where one ends or changes what the call or the release describes, "
    "give the newer state with its date and its [p:] token, never the older one as current."
)


# Compact structured evidence precedes bulky passages so CLI stdin limits never drop valuation,
# thesis verdicts, facts, or deck notes.
_PROMPT_ORDER = (
    "ticker",
    "period_end",
    "thesis_sha256",
    "valuation",
    "valuation_gaps",
    "owner_dcf",
    "case",
    "rules",
    "facts",
    "claims_due",
    "disclosure_changes",
    "accounting_breaks",
    "deck_notes",
    "sources",
    "later_announcements",
    "passages",
)


def compact_json(
    evidence: Mapping[str, Any],
    *,
    priority: Sequence[str] = _PROMPT_ORDER,
    tail: Sequence[str] = ("passages",),
) -> str:
    """Compact JSON placing structured high-signal keys before bulky passages/sections."""
    tail_set = set(tail)
    ordered = (
        {k: evidence[k] for k in priority if k in evidence and k not in tail_set}
        | {k: v for k, v in evidence.items() if k not in priority and k not in tail_set}
        | {k: evidence[k] for k in tail if k in evidence}
    )
    return json.dumps(ordered, separators=(",", ":"), default=str)


def prompt(bundle: dict[str, Any], notes: Sequence[dict[str, Any]] = ()) -> str:
    raw = {**bundle, "deck_notes": list(notes)} if notes else bundle
    later = "later_announcements" in bundle
    raw_case = bundle.get("case")
    has_case_cite = isinstance(raw_case, list) and any(
        isinstance(r, dict) and cast(dict[str, Any], r).get("cite") == "[t:case]"
        for r in cast(list[Any], raw_case)
    )
    case_rule = (
        "State the case verdict with its [t:case] cite, and in that sentence say the soft rules "
        "were not judged when its reason lists soft rules not ported (write it without a count). "
        if has_case_cite
        else "Do NOT cite [t:case] or invent any [t:...] token that is not present in the JSON. "
    )
    return (
        "You write one post-earnings readout. Follow the skill below, but you cannot run "
        "commands: the evidence is already gathered in the JSON that follows it. Cite only "
        "the cite tokens in that JSON. Every number must sit in a sentence with a cite whose "
        "value matches it at the precision you show, except an estimate of your own that you mark "
        "[e:estimate@<period>] or [e:scenario@<period>] as the skill says. Each rule carries the "
        "verdict code already judged: report it, do not re-judge it. A rule with "
        "excluding_one_time_items has a second verdict on figures excluding disclosed one-time "
        f"items: state both. {case_rule}"
        "Put each figure and its cite in one sentence, before the full stop: "
        "a cite in the next sentence does not count. "
        f"{DECK_RULE + ' ' if notes else ''}{LATER_RULE + ' ' if later else ''}Return only the Markdown body.\n\n"
        f"<skill>\n{skill()}\n</skill>\n\n<evidence>\n{compact_json(raw)}\n</evidence>"
    )


REVISIONS = 2  # the second is for the one to three figures that a first often leaves
MISCITED = {"uncited_figure", "figure_not_in_cited_source"}


def candidates(
    failures: Sequence[artifacts.GateFailure], passages: Sequence[dict[str, Any]]
) -> str:
    """For each uncited or wrongly cited figure, up to two evidence passages that state it."""
    lines: list[str] = []
    for failure in failures:
        wanted = next(artifacts.figures(failure.figure, financial_only=False), None)
        if failure.reason not in MISCITED or wanted is None:
            continue
        found = (
            f"- {failure.figure} is in {passage['cite']}: {line[:200]}"
            for passage in passages
            if (line := artifacts.stated_in(wanted, str(passage["text"])))
        )
        lines += islice(found, 2)
    return "\n".join(lines[:12])


def _is_year(cell: Mapping[str, Any]) -> bool:
    raw = str(cell.get("raw") or "").strip()
    return raw.isdigit() and 1900 <= int(raw) <= 2100


def _unscaled(store: KernelStore, failures: Sequence[artifacts.GateFailure]) -> list[str]:
    """Failed figures with a scale word whose digits a cited table or text passage prints with no
    scale on file. A bare year (``2026``, not ``$2026`` or ``2010.0``) is a date, not the digits
    of ``$2.0 billion``."""
    found: list[str] = []
    for failure in failures:
        wanted = next(artifacts.figures(failure.figure, financial_only=False), None)
        pids = {int(m) for m in re.findall(r"\[p:(\d+)\]", failure.sentence)}
        if failure.reason not in MISCITED or wanted is None or wanted.scale == 1.0 or not pids:
            continue
        printed: list[float] = []
        for row in store.passages(ids=sorted(pids)):
            cells = json.loads(row["cells_json"] or "[]")
            if cells:
                printed += [
                    abs(float(cell["value"]))
                    for cell in cells
                    if float(cell.get("scale") or 1.0) == 1.0
                    and not cell.get("percent")
                    and not _is_year(cell)
                ]
            elif row["kind"] == "document_text":
                printed += [
                    fig.value
                    for fig in artifacts.figures(
                        html.unescape(str(row["text"])), financial_only=False
                    )
                    if fig.scale == 1.0 and not fig.percent_like
                ]
        if any(
            abs(v * s - wanted.value) <= wanted.tolerance for v in printed for s in (1e3, 1e6, 1e9)
        ):
            found.append(failure.figure)
    return list(dict.fromkeys(found))[:12]


def _table_labels(store: KernelStore, failures: Sequence[artifacts.GateFailure]) -> list[str]:
    pids = sorted({int(m) for f in failures for m in re.findall(r"\[p:(\d+)\]", f.sentence)})
    labels = dict.fromkeys(
        label
        for row in (store.passages(ids=pids) if pids else ())
        for cell in json.loads(row["cells_json"] or "[]")
        if (label := str(cell.get("label") or "").strip())
    )
    return list(labels)[:12]


def _stated_in(store: KernelStore, fact_id: int, currency: str) -> list[str]:
    """The figure of ``fact_id`` for the same period in ``currency``, each with its own cite: a
    stored or newly derived fact, and up to two sentences of the period's documents."""
    row = store.facts_by_id([fact_id])[0]
    ticker, key = store.ticker(int(row["issuer_id"])), str(row["metric_key"])
    end, kind = str(row["period_end"])[:10], row["period_type"]
    formula = next((f for f in calc.FORMULAS if calc.metric_key(f) == key), row["formula_id"])
    out: list[str] = []
    if key.startswith("calc:") and formula:
        got = calc.derive_in_currency(store, ticker, str(formula), end, kind, currency)
        if not isinstance(got, calc.Failure):
            out.append(f"{drivers.shown(got[1].value, got[1].unit)} [f:{got[0]}]")
    else:
        held = facts.get(store, ticker, [key], periods=[end], period_type=kind, currency=currency)
        out += [
            f"{drivers.shown(f.value, calc.measure(f.unit, f.currency))} {f.cite}"
            for f in held.facts
            if f.value is not None and f.dims == (row["dims_json"] or "{}")
        ]
    words = [w for w in key.rpartition(":")[2].split("_") if w not in {"yoy", "growth"}]
    subject = re.escape(" ".join(words))
    wording = re.compile(rf"\b(?:{subject}{'|sales' if subject == 'revenue' else ''})\b")
    percent = row["unit"] in calc.PROPORTIONS
    said = (
        f'"{sentence[:300]}" [p:{passage["id"]}]'
        for doc in store.period_documents(int(row["issuer_id"]), end)
        for passage in store.passages(document_id=int(doc["id"]))
        if passage["kind"] != "table"
        for sentence in artifacts.sentences(str(passage["text"]))
        if currency in artifacts.currencies_named(sentence)
        and wording.search(sentence.lower())
        and any(figure.percent_like == percent for figure in artifacts.figures(sentence))
    )
    return out + list(islice(said, 2))


def currency_corrections(
    failures: Sequence[artifacts.GateFailure], store: KernelStore | None
) -> str:
    """For each figure given in a currency its fact is not in: the fact's own currency and, with
    a store, what is on file in the currency the writer named. ``""`` with no such failure."""
    lines: list[str] = []
    told = (artifacts.currency_told(failure) for failure in failures)
    for fact_id, own, said in dict.fromkeys(t for t in told if t is not None):
        lines.append(f"- [f:{fact_id}] is measured in {own}, not {said}. Name {own} beside it.")
        found = _stated_in(store, fact_id, said) if store is not None else []
        lines += [f"  The same measure in {said}: {figure}" for figure in found]
        if store is not None and not found:
            lines.append(f"  No {said} figure for it is on file, so give it in {own} only.")
    if not lines:
        return ""
    return (
        "\n\nCurrency basis corrections & appended data\n"
        "Growth or an amount in one currency is another figure in a second currency. Keep the "
        "analysis: correct the label, or give both figures, each with its own currency and cite. "
        "You may add the figures listed here:\n" + "\n".join(lines)
    )


def style_revision(body: str, failures: Sequence[artifacts.GateFailure]) -> str:
    """Lean body-only style/length revision prompt when all citations already pass the gate.

    Avoids re-sending the 200k-char evidence bundle when only non-blocking word-count or voice
    fixes are needed; instructs the model to preserve every existing figure and cite verbatim.
    """
    notes = "\n".join(
        f"- {f.reason}: {f.figure}" + (f" ({f.sentence})" if f.sentence else "")
        for f in failures[:12]
    )
    return (
        "The Markdown draft below already passed every citation gate check, but triggered these "
        "non-blocking style/length notes:\n\n"
        f"{notes}\n\n"
        "Tighten the prose and fix ONLY those style/length notes. Preserve all Markdown headings, "
        "tables, and section order. Keep EVERY cited figure and exact cite token ([f:...], "
        "[p:...], [s:...], [t:...], [e:...]) unchanged — do NOT add any new numbers or change "
        "any cite IDs. Return only the revised Markdown body.\n\n"
        f"<draft>\n{body}\n</draft>"
    )


def revision(
    first: str,
    failures: Sequence[artifacts.GateFailure],
    original: str,
    passages: Sequence[dict[str, Any]] = (),
    *,
    store: KernelStore | None = None,
) -> str:
    listed = "\n".join(f"- {f.reason}: {f.figure!r} in: {f.sentence[:200]}" for f in failures)
    if any(f.reason.startswith("verdict_mismatch") for f in failures):
        listed += (
            "\nA verdict_mismatch sentence may name only the code's verdict word: reword any "
            "other verdict word out (write 'no rule failed', not 'nothing is broken')."
        )
    if any(f.reason.startswith("verdict_not_stated") for f in failures):
        listed += (
            "\nA verdict_not_stated rule needs one sentence without would, could, if, unless or "
            "until that cites it and states its verdict as: met, on watch, broken or cannot be "
            "judged."
        )
    if any(f.reason == "case_unported_not_stated" for f in failures):
        listed += (
            "\nThe sentence that states the case verdict must also say, in the same sentence, "
            "that the soft rules were not judged (no count)."
        )
    if any(f.reason == "uncited_figure" for f in failures):
        listed += (
            "\nAn uncited_figure needs a cite token inside the same sentence as the figure, "
            "before its full stop. A cite in the next sentence does not count: put the cite "
            "after the figure in that sentence, or split the sentence so each figure has its own."
        )
    if any(f.reason.startswith(artifacts.ISSUER_MISMATCH) for f in failures):
        listed += (
            "\nFor an issuer_mismatch, cite this issuer's own fact for the figure. A figure of "
            "another company needs a [p:] or [s:] cite that states it. If neither is on file, "
            "remove it."
        )
    if any(f.reason == "estimate_not_recorded" for f in failures):
        listed += "\nThis text takes no estimates of your own: leave each [e:] figure out."
    elif any(f.reason.startswith("estimate_") for f in failures):
        listed += (
            "\nA figure marked [e:estimate@<period>] or [e:scenario@<period>] is your own view of a "
            "period not yet reported. Put the token straight after the figure and its unit."
        )
        hints = {
            "estimate_period_missing": "declare the period in the token, as in "
            "[e:estimate@FY2028]; a bare [e:estimate] or [e:scenario] is refused.",
            "estimate_period_invalid": "write the period as FY2028, 2028, Q4-2026, H1-2027, Y1 to "
            "Y10 or terminal; TTM, LTM and FY28 are refused.",
            "estimate_of_ended_period": "the declared period has already been reported. Give the "
            "reported figure with its own cite and no token, or estimate a later period.",
            "estimate_without_baseline": "cite the reported figure the estimate starts from "
            "([f:], [p:], [s:] or [t:]) on the same line.",
            "estimate_outside_forward_lane": "move the figure under ## Forward scenarios, "
            "## Forecast or ## Valuation drivers, or open its sentence with Estimate: or Scenario:.",
        }
        refused = {f.reason for f in failures}
        listed += "".join(f"\n{name}: {hint}" for name, hint in hints.items() if name in refused)
    if found := candidates(failures, passages):
        listed += (
            "\nEvidence passages that state these figures (cite one only when it means the same "
            f"metric and period):\n{found}"
        )
    if store is not None and (bare := _unscaled(store, failures)):
        listed += (
            "\nThe cited table or passage has no scale on file, so thousand, million or billion "
            f"cannot be checked there. Leave these figures out: {'; '.join(bare)}"
        )
    if ambig := [f for f in failures if f.reason == "table_cell_ambiguous"]:
        listed += (
            "\nA table_cell_ambiguous failure means multiple rows in the cited [p:...] release "
            "table hold that same figure, and the gate requires the sentence to include the exact "
            "full row label verbatim. Either cite an admitted [f:...] fact instead, copy the exact "
            "full row label verbatim into the sentence, or omit the duplicate figure."
        )
        if store is not None and (labels := _table_labels(store, ambig)):
            listed += "\nRow labels in cited table(s): " + "; ".join(labels)
    if any(f.reason == "prose_too_long" for f in failures):
        listed += (
            "\nprose_too_long: tighten the prose sharply — cut figure-stacked recaps and redundant "
            "bullets, keep the 2-3 load-bearing operational arguments, and stay under the word limit."
        )
    if any(f.reason == "false_absence_claim" for f in failures):
        listed += (
            "\nfalse_absence_claim: the evidence actually contains the item you called absent. "
            "Use the provided cites instead of claiming it is not covered or disclosed:\n"
            + "\n".join(
                f"- {f.detail}" for f in failures if f.reason == "false_absence_claim" and f.detail
            )
        )
    if any(f.reason == "raw_table_label" for f in failures):
        listed += (
            "\nraw_table_label: replace raw slide/table label strings (such as 'P&L: Gross Profit "
            "Margin (%)') with plain English metric names."
        )
    if any(f.reason == "evidence_dump_sentence" for f in failures):
        listed += (
            "\nevidence_dump_sentence: several paragraphs stack 5+ cited figures into one dense "
            "sentence. Break up figure-stacked sentences, state the business driver behind each "
            "number, and keep only the load-bearing figures."
        )
    listed += currency_corrections(failures, store)
    return (
        f"Your first body was refused by the gate:\n{listed}\n\n"
        f"<first_body>\n{first}\n</first_body>\n\nReturn the corrected full body only. Remove "
        "or re-cite every failing figure; do not invent a cite, and add no figure that the first "
        f"body did not have, except one this message allows.\n\n{original}"
    )


_LOCAL_REPAIR_REASONS = frozenset(
    {
        "uncited_figure",
        "figure_not_in_cited_source",
        artifacts.CURRENCY_MISMATCH,
        artifacts.ISSUER_MISMATCH,
        "unknown_citation",
    }
)


def failure_sig(failures: Sequence[artifacts.GateFailure]) -> tuple[tuple[str, str, str], ...]:
    return tuple((f.reason, f.figure, f.sentence) for f in failures)


def targeted_repair(
    body: str,
    failures: Sequence[artifacts.GateFailure],
    writer: Writer,
    ticker: str,
    passages: Sequence[dict[str, Any]] = (),
    *,
    store: KernelStore | None = None,
    extra_hints: Sequence[str] = (),
    max_paragraphs: int = 8,
    max_failures: int = 16,
) -> str | None:
    """Surgical paragraph-only citation repair for long drafts with local citation failures
    clustered in up to ``max_paragraphs`` unique paragraphs (at most ``max_failures`` total).
    Strictly allowlists local citation reasons so structural failures (``table_cell_ambiguous``,
    ``verdict_*``, ``case_*``, ``estimate_*``, prose/voice/absence checks) always fall back to
    ``loop.revision()`` with its specialized diagnostic hints."""
    if not failures or len(failures) > max_failures:
        return None
    if any(f.reason not in _LOCAL_REPAIR_REASONS for f in failures):
        return None
    if artifacts.has_trailing_prose(body):
        return None
    prose = artifacts.prose_body(body)
    paragraphs = prose.split("\n\n")
    if len(paragraphs) < 6:
        return None
    rendered_paras = [
        artifacts.render_facts(store, p)[0] if (store is not None and "{f:" in p) else p
        for p in paragraphs
    ]

    def _norm(text: str) -> str:
        return " ".join(text.split())

    orig_sents = [
        {_norm(s) for line in p.split("\n") for s in artifacts.sentences(line)} for p in paragraphs
    ]
    rend_sents = [
        {_norm(s) for line in p.split("\n") for s in artifacts.sentences(line)}
        for p in rendered_paras
    ]
    norm_orig = [_norm(p) for p in paragraphs]
    norm_rend = [_norm(p) for p in rendered_paras]
    target_idxs: list[int] = []
    for fail in failures:
        sent = fail.sentence.strip()
        norm_sent = _norm(sent)
        if not norm_sent:
            return None
        exact_sent = [
            i
            for i in range(len(paragraphs))
            if norm_sent in orig_sents[i] or norm_sent in rend_sents[i]
        ]
        if exact_sent:
            matched_idxs = exact_sent
        else:
            exact_sub = [
                i
                for i in range(len(paragraphs))
                if sent in paragraphs[i]
                or sent in rendered_paras[i]
                or norm_sent in norm_orig[i]
                or norm_sent in norm_rend[i]
            ]
            if len(exact_sub) == 1:
                matched_idxs = exact_sub
            elif len(exact_sub) > 1:
                return None
            elif len(norm_sent) >= 24:
                prefix = norm_sent[:80]
                prefix_hits = [
                    i
                    for i in range(len(paragraphs))
                    if prefix in norm_orig[i] or prefix in norm_rend[i]
                ]
                if len(prefix_hits) != 1:
                    return None
                matched_idxs = prefix_hits
            else:
                return None
        for idx in matched_idxs:
            if idx not in target_idxs:
                target_idxs.append(idx)
    if not target_idxs or len(target_idxs) > max_paragraphs:
        return None
    listed = "\n".join(
        f"- {f.reason} on `{f.figure}`{f' ({f.detail})' if f.detail else ''}: {f.sentence}"
        for f in failures
    )
    if found := candidates(failures, passages):
        listed += f"\nCandidate cites:\n{found}"
    if store is not None and (bare := _unscaled(store, failures)):
        listed += (
            "\nThe cited table or passage has no scale on file, so thousand, million or billion "
            f"cannot be checked there. Leave these figures out: {'; '.join(bare)}"
        )
    listed += currency_corrections(failures, store)
    if extra_hints:
        listed += "\nContext hints:\n" + "\n".join(f"- {h}" for h in extra_hints)
    para_forward = artifacts.forward_paragraphs(paragraphs)
    forward_targets = [i for i in target_idxs if para_forward[i]]
    if not forward_targets:
        cite_rule = (
            "every number needs a matching [f:id], [p:id], [s:id], or [t:rule] cite in the same "
            "sentence, or remove/rephrase an unsupported number qualitatively; do NOT add [e:...] "
            "estimate tags outside forward sections"
        )
    elif len(forward_targets) == len(target_idxs):
        cite_rule = (
            "every number needs a matching [f:id], [p:id], [s:id], [t:rule], or (with a baseline "
            "source cite in the same sentence) [e:scenario@FY20XX] cite, or remove/rephrase an "
            "unsupported number qualitatively"
        )
    else:
        allowed_list = ", ".join(str(i) for i in forward_targets)
        cite_rule = (
            "every number needs a matching [f:id], [p:id], [s:id], or [t:rule] cite in the same "
            "sentence, or remove/rephrase an unsupported number qualitatively; [e:scenario@FY20XX] "
            f"(with a baseline source cite) is allowed ONLY in forward paragraph(s) {allowed_list}"
        )
    chunk_map = {str(i): paragraphs[i] for i in target_idxs}
    repair_prompt = (
        f"Fix ONLY the failing sentences inside the numbered paragraphs below for {ticker} so "
        f"every figure passes the citation gate ({cite_rule}). Preserve any markdown heading line "
        "and do NOT invent any cite token or alter passing figures.\n\n"
        f"<gate_failures>\n{listed}\n</gate_failures>\n\n"
        f"<paragraphs_to_repair>\n{json.dumps(chunk_map, indent=1)}\n</paragraphs_to_repair>\n\n"
        "Return ONLY a JSON object mapping EVERY string paragraph index above to its repaired "
        "paragraph text."
    )
    raw = writer(repair_prompt, ticker)
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.DOTALL).strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        loaded: object = json.loads(text[start : end + 1])
    except ValueError:
        return None
    if not isinstance(loaded, dict):
        return None
    fixed = cast(dict[str, Any], loaded)
    if not all(
        str(i) in fixed and isinstance(fixed[str(i)], str) and str(fixed[str(i)]).strip()
        for i in target_idxs
    ):
        return None
    updated = list(paragraphs)
    for i in target_idxs:
        repaired_p = str(fixed[str(i)]).strip()
        orig_first = paragraphs[i].splitlines()[0] if paragraphs[i].splitlines() else ""
        if orig_first.startswith("#") and not repaired_p.startswith("#"):
            repaired_p = f"{orig_first}\n{repaired_p}"
        updated[i] = repaired_p
    repaired_prose = "\n\n".join(updated)
    return (
        artifacts.Written(repaired_prose, raw.model)
        if isinstance(raw, artifacts.Written)
        else repaired_prose
    )


@dataclass
class ReadoutResult:
    ticker: str
    period_end: str
    # saved | reused | kept | refused | refused_unchanged | skipped_protected | no_source | failed
    status: str
    artifact_id: int | None = None
    revisions: int = 0
    failures: list[dict[str, str]] = field(default_factory=list[dict[str, str]])
    reason: str | None = None
    first_draft: list[dict[str, str]] = field(default_factory=list[dict[str, str]])


def write_readout(
    store: KernelStore,
    ticker: str,
    period_end: str,
    writer: Writer,
    *,
    model: str | None,
    read_deck: Callable[[str, str], None] | None = None,
    force: bool = False,
) -> ReadoutResult:
    """One gated readout, or the saved one when its evidence is unchanged. ``read_deck`` runs
    only when a report is about to be written; deck notes stay outside the evidence hash, so
    they inform a new report and never cause one. ``force=True`` regenerates when the saved
    artifact for the same evidence was written by a different/legacy model (idempotent per
    ``(evidence, model)``, and subsequent ``force=False`` runs resolve to the forced row)."""
    from kernel import deck_notes  # it reads ``protected`` from this module

    issuer_id = store.issuer_id(ticker)
    assert issuer_id is not None
    bundle, day = readout_evidence(store, ticker, period_end, dt.date.today())
    if not bundle["passages"]:
        return ReadoutResult(ticker, period_end, "no_source")
    key = readout_key(bundle)
    forced_key = artifacts.input_hash([key, model]) if model else None
    if forced_key is not None:
        forced = store.artifact(
            kind=KIND, issuer_id=issuer_id, period_end=period_end, input_sha256=forced_key
        )
        if forced is not None:
            return ReadoutResult(ticker, period_end, "reused", int(forced["id"]))
    matched: Any = None
    for known in (key, _exact_key(bundle)):
        existing = store.artifact(
            kind=KIND, issuer_id=issuer_id, period_end=period_end, input_sha256=known
        )
        if existing is not None:
            matched = existing
            break
    replacing = False
    if matched is not None:
        if not force or not model or str(matched["model"] or "").strip() == model:
            return ReadoutResult(ticker, period_end, "reused", int(matched["id"]))
        assert forced_key is not None
        key = forced_key
        replacing = True
    today = [
        row
        for row in store.artifacts_for(issuer_id, KIND)
        if str(row["period_end"])[:10] == period_end and _hours_since(str(row["created_at"])) < 24
    ]
    if not replacing and len(today) >= MAX_REWRITES:
        why = f"{len(today)} readouts of this quarter were saved in 24 hours"
        return ReadoutResult(ticker, period_end, "kept", int(today[0]["id"]), reason=why)
    # A new gate, prompt or model tries again at once; unchanged ones wait, then stop.
    gate = f"{artifacts.GATE_VERSION}/{PROMPT_VERSION}/{model}"
    if store.refused("readout", key, gate):
        return ReadoutResult(ticker, period_end, "refused_unchanged")
    if read_deck is not None:
        read_deck(ticker, period_end)
    notes = deck_notes.evidence(store, issuer_id, period_end)
    owner = thesis.require_if_checked(store, ticker, thesis.get(ticker))
    asked = prompt(bundle, notes)
    texts = [*bundle["passages"], *bundle.get("later_announcements", ()), *notes]
    priced = (  # code-written
        f"{valuation.HEADING}\nNot calculated: {UNPRICED}."
        if day is None
        else valuation.section(store, ticker, period_end, day)
    )
    body = assembled(store, ticker, period_end, writer(asked, ticker), priced, as_of=day)
    result = artifacts.SaveResult(saved=False)
    first: list[dict[str, str]] = []  # why the first draft failed: kept in the run record
    stopped = f"The gate refused every draft of the {period_end} readout."  # the alert's key
    present_topics: dict[str, str] = {}
    if isinstance(bundle.get("owner_dcf"), dict):
        present_topics["owner_dcf"] = drivers.owner_dcf_topic_hint(
            cast(dict[str, Any], bundle["owner_dcf"])
        )
    verdicts, unported = artifacts.stored_verdicts(store, issuer_id, period_end, owner)
    reported = artifacts.Reported(period_end, store.fiscal_year_end_month(issuer_id))
    blocking_prose: list[artifacts.GateFailure] = []
    failed_targeted_sig: tuple[tuple[str, str, str], ...] | None = None
    fallback: str | None = None
    for attempt in range(REVISIONS + 1):
        prose_fails = artifacts.prose_checks(
            body,
            max_words=2_600 if attempt == 0 else None,
            present_topics=present_topics,
            store=store,
            check_voice=(attempt == 0),
        )
        blocking_prose = [f for f in prose_fails if f.reason == "false_absence_claim"]
        if prose_fails and attempt < REVISIONS:
            _, gate_fails, _ = artifacts.settled(
                store,
                body,
                owner,
                verdicts,
                unported,
                reported=reported,
                issuer_id=issuer_id,
            )
            if not gate_fails and not blocking_prose and fallback is None:
                fallback = body
            combined = [*prose_fails, *gate_fails]
            if attempt == 0:
                first = [asdict(f) for f in combined][:20]
            rev_prompt = (
                style_revision(body, prose_fails)
                if not gate_fails and not blocking_prose
                else revision(body, combined, asked, texts, store=store)
            )
            revised = writer(rev_prompt, ticker)
            body = assembled(store, ticker, period_end, revised, priced, as_of=day)
            continue
        if blocking_prose:
            result = artifacts.SaveResult(saved=False, failures=blocking_prose)
            break
        result = artifacts.save(
            store,
            kind=KIND,
            ticker=ticker,
            period_end=period_end,
            body_md=body,
            input_sha256=key,
            model=model,
            prompt_version=DECK_PROMPT_VERSION if notes else PROMPT_VERSION,
            thesis=owner,
        )
        if result.saved:
            if store.alert_exists(issuer_id, REFUSED_ALERT, stopped, open_only=True):
                own = not store.in_transaction
                store.resolve_alerts(issuer_id, REFUSED_ALERT, stopped, _now())
                if own:
                    store.commit()
            return ReadoutResult(
                ticker, period_end, "saved", result.artifact_id, attempt, first_draft=first
            )
        if attempt == 0:
            first = [asdict(f) for f in result.failures][:20]
        if attempt < REVISIONS:
            comb = [*prose_fails, *result.failures]
            repaired = targeted_repair(
                body,
                comb,
                writer,
                ticker,
                texts,
                store=store,
                extra_hints=list(present_topics.values()),
            )
            if repaired is None:
                failed_targeted_sig = failure_sig(comb)
            revised = (
                repaired
                if repaired is not None
                else writer(revision(body, comb, asked, texts, store=store), ticker)
            )
            body = assembled(store, ticker, period_end, revised, priced, as_of=day)
    if (
        not result.saved
        and not blocking_prose
        and result.failures
        and failure_sig(result.failures) != failed_targeted_sig
    ):
        rescued = targeted_repair(
            body,
            result.failures,
            writer,
            ticker,
            texts,
            store=store,
            extra_hints=list(present_topics.values()),
            max_paragraphs=4,
        )
        if rescued is not None:
            body = assembled(store, ticker, period_end, rescued, priced, as_of=day)
            result = artifacts.save(
                store,
                kind=KIND,
                ticker=ticker,
                period_end=period_end,
                body_md=body,
                input_sha256=key,
                model=model,
                prompt_version=DECK_PROMPT_VERSION if notes else PROMPT_VERSION,
                thesis=owner,
            )
            if result.saved:
                if store.alert_exists(issuer_id, REFUSED_ALERT, stopped, open_only=True):
                    own = not store.in_transaction
                    store.resolve_alerts(issuer_id, REFUSED_ALERT, stopped, _now())
                    if own:
                        store.commit()
                return ReadoutResult(
                    ticker,
                    period_end,
                    "saved",
                    result.artifact_id,
                    REVISIONS + 1,
                    first_draft=first,
                )
    if not result.saved and fallback is not None:
        body = fallback
        result = artifacts.save(
            store,
            kind=KIND,
            ticker=ticker,
            period_end=period_end,
            body_md=body,
            input_sha256=key,
            model=model,
            prompt_version=DECK_PROMPT_VERSION if notes else PROMPT_VERSION,
            thesis=owner,
        )
        if result.saved:
            if store.alert_exists(issuer_id, REFUSED_ALERT, stopped, open_only=True):
                own = not store.in_transaction
                store.resolve_alerts(issuer_id, REFUSED_ALERT, stopped, _now())
                if own:
                    store.commit()
            return ReadoutResult(
                ticker,
                period_end,
                "saved",
                result.artifact_id,
                REVISIONS,
                first_draft=first,
            )
    failures = [asdict(f) for f in result.failures][:20]
    detail = {
        "ticker": ticker,
        "period_end": period_end,
        "input_sha256": key,
        "gate": gate,
        "failures": failures,
        "body_md": body,
    }
    stamp = _now()
    own = not store.in_transaction
    if own:
        store.begin()
    store.insert_one(
        "runs",
        {
            "job": "readout",
            "started_at": stamp,
            "ended_at": stamp,
            "status": "refused",
            "reason_code": "gate_refused",
            "detail_json": json.dumps(detail),
        },
    )
    tries, _ = store.refusal_attempts("readout", key, gate)
    if tries >= MAX_REFUSAL_RETRIES and not store.alert_exists(
        issuer_id, REFUSED_ALERT, stopped, open_only=True
    ):
        reasons = ", ".join(sorted({f["reason"].partition(":")[0] for f in failures}))
        store.insert_one(
            "alerts",
            {
                "issuer_id": issuer_id,
                "kind": REFUSED_ALERT,
                "body": f"{stopped} Tries: {tries}. Last reasons: {reasons}. The loop writes it "
                f"again when the evidence, gate, prompt or model changes. [q:{period_end}]",
                "created_at": stamp,
            },
        )
    if own:
        store.commit()
    return ReadoutResult(
        ticker, period_end, "refused", revisions=REVISIONS, failures=failures, first_draft=first
    )


def due_periods(store: KernelStore, ticker: str, since: str) -> list[str]:
    """The quarters with a source since ``since``, one date each. When a 52/53-week quarter's
    documents carry two dates, the newest readout's date stands, so a quarter already written
    is not written again under the other; before any readout, the issuer's own quarter end."""
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return []
    held = Counter(
        str(doc["period_end"])[:10]
        for doc in store.documents(issuer_id=issuer_id, kinds=sorted(SOURCE_KINDS))
        if doc["period_end"]
    )
    written: dict[str, int] = {}  # quarter end -> its newest readout (listed first)
    for readout in store.artifacts_for(issuer_id, KIND):
        written.setdefault(str(readout["period_end"])[:10], int(readout["id"]))
    out: list[str] = []
    for ends in facts.quarters(held):
        if ends[-1] < since:
            continue
        own = facts.fact_end(store, issuer_id, ends[-1])
        out.append(max(ends, key=lambda e: (written.get(e, 0), e == own, held[e], e)))
    return out


def _missing_first(store: KernelStore, names: Sequence[str], since: str) -> list[str]:
    """The names in the order a pass takes them: a quarter with a source and no readout, then no
    readout at all since ``since``, then the rest; each group keeps the order given."""

    def rank(ticker: str) -> int:
        issuer_id = store.issuer_id(ticker)
        if issuer_id is None:
            return 1
        ends = {str(r["period_end"])[:10] for r in store.artifacts_for(issuer_id, KIND)}
        if any(end not in ends for end in due_periods(store, ticker, since)):
            return 0
        return 2 if any(end >= since for end in ends) else 1

    return sorted(names, key=rank)


BUSY_HOURS = 6  # a "running" row older than this is a killed pass, not a live one


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def _hours_since(stamp: str) -> float:
    return (dt.datetime.now(dt.UTC) - when(stamp)).total_seconds() / 3600


def run_once(
    store: KernelStore,
    db: Path,
    *,
    since: str,
    writer: Writer | None,
    model: str | None,
    now: Callable[[], dt.datetime] = now_pt,
    sec: bool = True,
    tracker: str | None = None,
    brief_writer: Writer | None = None,
    claims_writer: Writer | None = None,
    tone_writer: Writer | None = None,
    kpi_writer: Writer | None = None,
    deck_writer: PdfWriter | None = None,
    decision_grader: Writer | None = None,
    root: Path = thesis.DEFAULT_ROOT,
    risk_source: market.Source | None = None,
    cma_out: Path | None = None,
    only: Sequence[str] = (),
) -> dict[str, Any]:
    """One loop pass. Each step commits on its own, so a failure keeps earlier work. The
    daily duties run last, so a prediction grade sees this pass's readouts. ``only`` refreshes
    those names now (an owner request); the book-wide daily duties then wait for a full pass.
    The run is ``partial`` when some items failed and others finished, and ``failed`` when none
    finished or the pass itself stopped. ``kernel loop`` exits 1 for both on purpose: the
    scheduler shows that something needs a look, and the run's status says how much."""
    started = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    store.begin()
    busy = store.last_run("earnings_loop")
    if busy and busy["status"] == "running" and _hours_since(str(busy["started_at"])) < BUSY_HOURS:
        store.rollback()  # another pass is writing: the task limit can end Windows' task early
        return {"status": "skipped", "reason": f"loop run {busy['id']} is still running"}
    run_id = store.insert_one(
        "runs", {"job": "earnings_loop", "started_at": started, "status": "running"}
    )
    store.commit()
    detail: dict[str, Any] = {
        "roster": roster.sync_portfolio(store, tracker) if tracker else None,
        "book": portfolio.sync(store, tracker, today=now().date()) if tracker else None,
        "market": None,
        "retried": {},
        "transcripts": {},
        "insiders": {},
        "tone": {},
        "call_kpis": {},
        "sweep": {},
        "sec": {},
        "filings": {},
        "ir_docs": {},
        "readouts": [],
        "prebriefs": [],
        "commitments": [],
        "deck_notes": [],
        "seconds": {},
    }
    try:
        _pass(store, detail, since=since, writer=writer, model=model, now=now, sec=sec,
              brief_writer=brief_writer, claims_writer=claims_writer,
              tone_writer=tone_writer, kpi_writer=kpi_writer, deck_writer=deck_writer,
              root=root, only=only)  # fmt: skip
        detail["daily"] = (
            "skipped: one-name refresh"
            if only
            else daily(
                store,
                now=now,
                tracker=tracker,
                risk_source=risk_source,
                cma_out=cma_out,
                root=root,
            )
        )
        if not only and decision_grader is not None and not protected(now()):
            from kernel import decisions

            with _timed(detail["seconds"], "decisions_grade"):
                try:
                    detail["decisions_graded"] = decisions.grade(
                        store, decision_grader, limit=3, only_with_notes=True
                    )
                except llm.LLMError as error:
                    if store.in_transaction:
                        store.rollback()
                    detail["decisions_graded"] = {
                        "status": "skipped_protected"
                        if error.reason == "protected_window"
                        else "deferred"
                        if llm.deferrable(error)
                        else "failed",
                        "reason": error.reason,
                    }
    except BaseException as error:  # never leave the run row at "running"
        if store.in_transaction:
            store.rollback()
        detail["error"] = f"{type(error).__name__}: {str(error)[:200]}"
        store.begin()
        store.finish_run(
            run_id,
            status="failed",
            ended_at=dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            detail_json=json.dumps(detail, sort_keys=True, default=str),
        )
        store.commit()
        raise
    written = {r["status"] for r in detail["readouts"] + detail["prebriefs"]}
    claims = {r["status"] for r in detail["commitments"]}
    # claims kept from an earlier pass do not make a pass whose every report failed ``partial``
    finished = (written | (claims - {"reused"})) & FINISHED
    status = "ok" if not (written | claims) & FAILED else "partial" if finished else "failed"
    store.begin()
    store.finish_run(
        run_id,
        status=status,
        ended_at=dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        detail_json=json.dumps(detail, sort_keys=True, default=str),
    )
    store.commit()
    return {"run_id": run_id, "status": status, **detail}


def _failure(store: KernelStore, error: Exception) -> str:
    if store.in_transaction:
        store.rollback()
    return f"failed: {type(error).__name__}: {str(error)[:200]}"


def _extracted(store: KernelStore, document_id: int) -> str:
    """Extract one document; a bad one is recorded and the pass goes on. A release with text
    and no fact says ``text_only``."""
    try:
        done = extract.document(store, document_id)
        return extract.TEXT_ONLY if done.reason == extract.TEXT_ONLY else done.status
    except Exception as error:
        return _failure(store, error)


@contextmanager
def _timed(seconds: dict[str, float], step: str) -> Generator[None]:
    """Add one step's time to the pass record, so a slow pass shows where its time went."""
    began = time.monotonic()
    try:
        yield
    finally:
        seconds[step] = round(seconds.get(step, 0.0) + time.monotonic() - began, 2)


def acquire_issuer(
    store: KernelStore, ticker: str, *, since: str, today: dt.date, seconds: dict[str, float]
) -> dict[str, Any]:
    """One issuer's network steps. They run in autocommit, so no fetch holds the write lock
    (a filing's documents and each extraction still commit together); a failed step or
    document is recorded and the rest go on."""
    out: dict[str, Any] = {}

    def retried() -> list[str]:
        """Kept sources no earlier pass could read: a document is fetched only once, so one
        failed extraction would leave its quarter without a source. A release that gave text
        and no fact is read again when the readers have changed since."""
        issuer_id = store.issuer_id(ticker)
        if issuer_id is None:
            return []
        said = [
            (doc, extract.retry_text_only(store, int(doc["id"])))
            for doc in extract.text_only_due(store, issuer_id, since=since)
        ]
        said += [
            (doc, _extracted(store, int(doc["id"])))
            for doc in store.documents(issuer_id=issuer_id, kinds=sorted(SOURCE_KINDS))
            if str(doc["period_end"] or "")[:10] >= since
            and doc["bytes_status"] == "copied"
            and not store.document_has_content(int(doc["id"]))
        ]
        return [f"{str(doc['period_end'])[:10]}:{doc['kind']}:{text}" for doc, text in said]

    def filed_with_sec() -> list[str]:
        shown: list[str] = []
        filed = acquire.sec_filings(store, ticker=ticker, since=since)
        filed += acquire.sec_announcements(store, ticker=ticker, since=since)
        # segment history wants 8 quarters of instances, more than the readout window
        filed += acquire.sec_instances(store, ticker=ticker, since=quarter_before(since, 24))
        for item in filed:
            said = item.reason or item.status
            if item.document_id is not None and not item.reused:
                extracted = _extracted(store, item.document_id)
                if extracted == extract.TEXT_ONLY or extracted.startswith("failed"):
                    said = extracted
            shown.append(said)
        return shown

    def companyfacts() -> str | None:
        got = acquire.sec_sync(store, ticker=ticker, period_end=since, if_filed=True)
        if got.status == "unchanged":
            return got.status
        return _extracted(store, got.document_id) if got.document_id else got.reason

    steps: dict[str, Callable[[], Any]] = {
        "retried": retried,  # first: a document this pass fails to read waits for the next
        "sec": companyfacts,
        "filings": filed_with_sec,
        "ir_docs": lambda: [
            f"{item.period_end}:{item.kind}:{item.reason or item.status}"
            for item in ir_docs.sync(store, ticker, since=since)
        ],
        "transcripts": lambda: [
            f"{f.period_end}:{f.source}:{f.reason or f.status}"
            for f in transcripts.sync(store, ticker, since=since, today=today)
        ],
        "insiders": lambda: insiders.sync(store, ticker, since=since),
    }
    with store.autocommit():
        for name, step in steps.items():
            with _timed(seconds, name):
                try:
                    out[name] = step()
                except Exception as error:
                    out[name] = _failure(store, error)
    return out


def _in_turn(names: Sequence[str]) -> Iterator[str]:
    """The names one at a time; every step for one name shares one fetch of its SEC index."""
    for ticker in names:
        with acquire.one_index():
            yield ticker


def _pass(
    store: KernelStore,
    detail: dict[str, Any],
    *,
    since: str,
    writer: Writer | None,
    model: str | None,
    now: Callable[[], dt.datetime],
    sec: bool,
    brief_writer: Writer | None,
    claims_writer: Writer | None,
    tone_writer: Writer | None,
    root: Path,
    kpi_writer: Writer | None = None,
    deck_writer: PdfWriter | None = None,
    only: Sequence[str] = (),
) -> None:
    from kernel import call_kpis, deck_notes  # they read ``protected`` from this module

    seconds: dict[str, float] = detail["seconds"]
    decks = (
        deck_notes.Reader(
            store, deck_writer, model="purpose:deck_notes", now=now, said=detail["deck_notes"]
        )
        if deck_writer is not None
        else None
    )
    names = [t.upper() for t in only] or _missing_first(store, covered(store, root), since)
    if sec:  # network sources: prices and consensus before readouts price their section
        with store.autocommit(), _timed(seconds, "market"):
            synced = valuation.sync_market(store, names, now().date())
        detail["market"] = {s.ticker: s.status for s in synced if s.status != "ok"} or "ok"
    for ticker in _in_turn(names):
        if sec:
            today = now().date()
            fetched = acquire_issuer(store, ticker, since=since, today=today, seconds=seconds)
            for name, said in fetched.items():
                detail[name][ticker] = said
            if tone_writer is not None and not protected(now()):  # outside a transaction
                with _timed(seconds, "tone"):
                    detail["tone"][ticker] = sweep.score_tone(
                        store, ticker, lambda asked, t=ticker, w=tone_writer: w(asked, t)
                    )
            if kpi_writer is not None and call_kpis.specs(ticker):  # call-only KPIs, once each
                with _timed(seconds, "call_kpis"):
                    read = call_kpis.run(  # checks the protected windows before each call
                        store,
                        ticker,
                        lambda asked, t=ticker, w=kpi_writer: w(asked, t),
                        model="purpose:call_kpis",
                        now=now,
                    )
                detail["call_kpis"][ticker] = [r for r in read if r["status"] != "reused"]
            # it may fetch annual reports; its alerts are idempotent
            with store.autocommit(), _timed(seconds, "sweep"):
                try:
                    detail["sweep"][ticker] = sweep.run(store, ticker, root)
                except Exception as error:  # a detector fault must not stop the readouts
                    detail["sweep"][ticker] = _failure(store, error)
        for period_end in due_periods(store, ticker, since):
            if writer is None:
                continue
            if protected(now()):
                detail["commitments"].append(
                    {"ticker": ticker, "period_end": period_end, "status": "skipped_protected"}
                )
                detail["readouts"].append(
                    asdict(ReadoutResult(ticker, period_end, "skipped_protected"))
                )
                continue
            # For a brand-new quarter (no saved readout yet), read its slide deck before
            # commitments so guidance on slides feeds both commitments and the new readout.
            if decks is not None:
                iid = store.issuer_id(ticker)
                has_readout = iid is not None and any(
                    str(r["period_end"])[:10] == period_end for r in store.artifacts_for(iid, KIND)
                )
                if not has_readout:
                    decks.read(ticker, period_end)
            # Extract forward guidance BEFORE writing the readout so the new quarter's readout
            # and snapshot see this quarter's newly admitted guidance immediately.
            with _timed(seconds, "commitments"):
                detail["commitments"].append(
                    _commitments(store, ticker, period_end, claims_writer or writer, model)
                )
            if protected(now()):
                detail["readouts"].append(
                    asdict(ReadoutResult(ticker, period_end, "skipped_protected"))
                )
                continue
            try:
                with _timed(seconds, "readouts"):
                    result = write_readout(
                        store,
                        ticker,
                        period_end,
                        writer,
                        model=model,
                        read_deck=decks.read if decks else None,
                    )
            except llm.LLMError as error:
                if store.in_transaction:
                    store.rollback()
                if error.reason == "protected_window":
                    result = ReadoutResult(ticker, period_end, "skipped_protected")
                else:
                    result = ReadoutResult(
                        ticker,
                        period_end,
                        "failed",
                        reason=f"{type(error).__name__}: {str(error)[:200]}",
                    )
            except Exception as error:  # one issuer's failure must not stop the rest
                if store.in_transaction:
                    store.rollback()
                result = ReadoutResult(
                    ticker,
                    period_end,
                    "failed",
                    reason=f"{type(error).__name__}: {str(error)[:200]}",
                )
            detail["readouts"].append(asdict(result))
        if writer is not None and not protected(now()):
            with _timed(seconds, "prebriefs"):
                detail["prebriefs"].append(
                    prebrief_step(store, ticker, brief_writer or writer, now().date(), model, sec)
                )
    if decks is not None:  # decks of quarters already reported, once every report is written
        with _timed(seconds, "deck_notes"):
            for ticker in names:
                for period_end in due_periods(store, ticker, since):
                    decks.read(ticker, period_end)
    if sec:  # ranked across the book, so after every issuer's reports are in
        store.begin()
        with _timed(seconds, "similarity"):
            detail["sweep"]["book_similarity"] = sweep.similarity(store)
        store.commit()


def done_today(store: KernelStore, today: dt.date) -> set[str]:
    """The daily duties already finished on this local date."""
    done: set[str] = set()
    for row in store.runs(DAILY):
        got = json.loads(row["detail_json"] or "{}")
        if got.get("date") == today.isoformat():
            reread = got.get("results", {}).get(RELEASE_REREAD)
            if isinstance(reread, dict) and cast(dict[str, Any], reread).get("read"):
                done -= {"scale", "ratios"}  # the figures they read have changed
            done |= set(got.get("done", []))
    return done


def release_reread(
    store: KernelStore, tickers: Sequence[str], today: dt.date
) -> tuple[dict[str, Any], bool]:
    """Read a company's kept releases again when the reader's code changes or the SEC's figures
    for it are newer than the last read, at most five minutes of starts. Nothing else reads a
    release twice."""
    deadline = time.monotonic() + 300
    code = extract.reader_version()
    date = today.isoformat()
    latest: dict[str, str] = {}
    tried: set[tuple[str, str]] = set()
    for row in store.runs(RELEASE_REREAD):
        note = json.loads(row["detail_json"] or "{}")
        ticker = note["ticker"]
        if row["status"] == "ok":
            latest[ticker] = note["reader"]
        if note["date"] == date:
            tried.add((ticker, note["reader"]))

    read: dict[str, dict[str, int]] = {}
    failed: dict[str, str] = {}
    complete = True
    for ticker in tickers:
        issuer_id = store.issuer_id(ticker)
        filed = (
            store.documents(issuer_id=issuer_id, kinds=["sec_companyfacts_snapshot"])
            if issuer_id
            else []
        )
        reader = f"{code}+{max((int(doc['id']) for doc in filed), default=0)}"
        if latest.get(ticker) == reader or (ticker, reader) in tried:
            continue
        if issuer_id is None or not any(
            doc["bytes_status"] == "copied"
            and doc["sha256"]
            and store.document_has_content(int(doc["id"]))
            for doc in store.documents(issuer_id=issuer_id, kinds=sorted(extract.RELEASE_KINDS))
        ):
            continue
        if time.monotonic() >= deadline:
            complete = False
            break
        started = _now()
        detail: dict[str, Any] = {
            "ticker": ticker, "date": date, "reader": reader, "counts": {}, "held": [],
        }  # fmt: skip
        try:
            got = extract.repair_facts(store, ticker, apply=True, releases_only=True)
            detail.update(counts=got["counts"], held=got["held"], tables=got["tables"])
            read[ticker] = {**got["counts"], "held": len(got["held"]), "tables": got["tables"]}
            if got["unread"]:  # looked at again tomorrow
                failed[ticker] = f"stored file missing: documents {got['unread'][:5]}"
                detail["reason"] = failed[ticker]
        except Exception as error:
            failed[ticker] = _failure(store, error)
            detail["reason"] = failed[ticker]
        store.begin()
        store.insert_one(
            "runs",
            {
                "job": RELEASE_REREAD,
                "started_at": started,
                "ended_at": _now(),
                "status": "failed" if ticker in failed else "ok",
                "detail_json": json.dumps(detail, sort_keys=True),
            },
        )
        store.commit()
    return {"reader": code, "read": read, "failed": failed, "complete": complete}, complete


def core_ratios(store: KernelStore, tickers: Sequence[str], today: dt.date) -> dict[str, Any]:
    """``CORE_RATIOS`` stored for each name's last ``RATIO_PERIODS`` periods with revenue. A
    ratio its inputs do not support is left out. One name's failure does not stop the others."""
    derived = 0
    failed: dict[str, str] = {}
    for ticker in tickers:
        if store.issuer_id(ticker) is None:
            continue
        store.begin()
        try:
            periods = sorted(
                (
                    period
                    for period in calc.series(store, ticker, "fin:revenue")
                    if issuers.single_period(ticker, period[1]) and period[0] <= today.isoformat()
                ),
                key=lambda period: period[0],
                reverse=True,
            )[:RATIO_PERIODS]
            got = [
                calc.derive(store, ticker, formula_id, end, period_type)
                for end, period_type in periods
                for formula_id in CORE_RATIOS
            ]
            store.commit()
            derived += sum(not isinstance(one, calc.Failure) for one in got)
        except Exception as error:
            store.rollback()
            failed[ticker] = f"{type(error).__name__}: {str(error)[:200]}"
    return {"derived": derived, "failed": failed}


def dcf_after_print(store: KernelStore, tickers: Sequence[str], today: dt.date) -> dict[str, Any]:
    """Rebuild each name's DCF when its newest reported quarter was filed after the run's basis
    (its capture, for a rebuilt run; else the date its assumptions were set). An owner-entered
    model, one with nothing to rebuild from, a failure, a new calculation rule and a value that
    moves by over 10% apart from the price input (``dcf.hold``) are not saved: ``needs_review``
    names each until the owner sets it."""
    from kernel import dcf  # build on loop

    rebuilt: dict[str, str] = {}
    review: dict[str, str] = {}
    current = 0
    for ticker in tickers:
        issuer_id, row = store.issuer_id(ticker), dcf.latest(store, ticker)
        quarters = store.quarter_ends(issuer_id) if issuer_id and row else []
        if not quarters:
            continue
        assert issuer_id is not None and row is not None
        detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
        source = cast(dict[str, Any], detail.get("source") or {})
        refreshed = source.get("kind") == "full_refresh"
        basis = str(row["captured_at"] if refreshed else dcf.inputs_as_of(row))
        filed = [
            str(d["filed_at"])
            for d in store.documents(issuer_id=issuer_id)
            if d["filed_at"] and str(d["period_end"])[:10] == quarters[0][0]
        ]
        if max(filed, default=quarters[0][0]) <= basis:
            current += 1
        elif (engine := detail.get("engine")) in dcf.NOT_REFRESHED:
            review[ticker] = dcf.NOT_REFRESHED[engine]
        else:
            store.begin()
            try:
                new = dcf.rebuild(store, ticker, on=today.isoformat(), allow_jump=True)
                assert not isinstance(new, dict)  # not a preview
                if held := dcf.hold(row, new):
                    store.rollback()
                    review[ticker] = held
                else:
                    store.commit()
                    rebuilt[ticker] = f"[s:{new['id']}]"
            except Exception as error:  # one name's failure must not stop the others
                store.rollback()
                review[ticker] = f"{type(error).__name__}: {str(error)[:200]}"
    return {"rebuilt": rebuilt, "needs_review": review, "current": current}


def dcf_review(store: KernelStore) -> dict[str, str]:
    """The models the newest ``dcf`` duty could not rebuild after a print, each with why."""
    for row in reversed(store.runs(DAILY)):
        result = json.loads(row["detail_json"] or "{}").get("results", {}).get("dcf")
        if isinstance(result, dict):
            return cast(dict[str, str], result.get("needs_review") or {})
    return {}


def daily(
    store: KernelStore,
    *,
    now: Callable[[], dt.datetime],
    tracker: str | None,
    risk_source: market.Source | None,
    cma_out: Path | None = None,
    root: Path = thesis.DEFAULT_ROOT,
) -> dict[str, Any]:
    """Daily duties run once per local date each. A failure or unreachable tracker leaves the
    duty for the next pass. Each pass that runs one is a ``daily_duties`` run."""
    from kernel import decisions, risk, scale  # build on loop

    today = now().date()
    done = done_today(store, today)
    results: dict[str, Any] = {}
    finished: list[str] = []
    seconds: dict[str, float] = {}

    def attempt(name: str, call: Callable[[], tuple[Any, bool]]) -> None:
        try:
            with _timed(seconds, name):
                got, complete = call()
        except Exception as error:  # one duty's failure must not stop the others
            if store.in_transaction:
                store.rollback()
            results[name] = f"failed: {type(error).__name__}: {str(error)[:200]}"
            return
        results[name] = got
        if complete:
            finished.append(name)

    def priced() -> tuple[Any, bool]:
        assert risk_source is not None
        with store.autocommit():  # it fetches closes and macro series between writes
            got = risk.sync(store, risk_source, today=today)
        # done when it stored something or nothing failed; every fetch failing retries next pass
        return got, got["status"] == "ok" or bool(got.get("rows") or got.get("facts"))

    def exported() -> tuple[Any, bool]:
        assert cma_out is not None
        export = portfolio.book_cma(store, on=today.isoformat())
        if export is None:  # waits for history, not for another pass today
            return "too little shared daily price history", True
        portfolio.save_vol(store, export, today.isoformat())
        partial = cma_out.with_name(cma_out.name + ".partial")
        partial.write_text(json.dumps(export, indent=2), encoding="utf-8")
        os.replace(partial, cma_out)
        return {"written": cma_out.name}, True

    def synced_decisions() -> tuple[Any, bool]:
        got = decisions.sync(store, tracker, today)
        return got, got["status"] == "ok"

    def fitted() -> tuple[Any, bool]:  # legacy stage 0f: after risk.sync's closes
        names = [r["ticker"] for r in roster.owner_list(store, "evaluation")]
        return risk.save_fits(store, names, today.isoformat()), True

    def scanned() -> tuple[Any, bool]:  # legacy stage 3: scale errors marked suspect
        return scale.scan(store, covered(store, root)), True

    def sectioned() -> tuple[Any, bool]:
        since = quarter_before(today.isoformat(), 24)
        ids = {t: store.issuer_id(t) for t in covered(store, root)}
        got = {t: extract.resection_issuer(store, i, since=since) for t, i in ids.items() if i}
        return {t: n for t, n in got.items() if n}, True

    def rated() -> tuple[Any, bool]:
        got = core_ratios(store, covered(store, root), today)
        return got, not got["failed"]

    def reread() -> tuple[Any, bool]:
        return release_reread(store, covered(store, root), today)

    if "risk" not in done and risk_source is not None:
        attempt("risk", priced)
    if "book_cma" not in done and cma_out is not None:
        attempt("book_cma", exported)
    if "decisions" not in done and tracker is not None:
        attempt("decisions", synced_decisions)
    if "fit" not in done:
        attempt("fit", fitted)
    if "sections" not in done:  # a newer section parser reaches the window's kept reports
        attempt("sections", sectioned)
    attempt(RELEASE_REREAD, reread)  # a reader change can land even after today's duties ran
    got = results[RELEASE_REREAD]
    repaired = cast(dict[str, Any], got) if isinstance(got, dict) else {}
    complete = bool(repaired.get("complete"))
    attempted = complete and bool(repaired["read"] or repaired["failed"])
    if complete and not attempted and RELEASE_REREAD in done:
        del results[RELEASE_REREAD]
        finished.remove(RELEASE_REREAD)
    if complete and ("scale" not in done or attempted):
        attempt("scale", scanned)
    if complete and ("ratios" not in done or "scale" in finished):  # after scale marks
        attempt("ratios", rated)
    if "guards" not in done:  # in code, no LLM: the thesis guards that cannot fire
        attempt("guards", lambda: (guards.record(store, covered(store, root), root), True))
    if "routes" not in done:  # which model answers what, logged when it changes
        attempt("routes", lambda: (harness.sync(store), True))
    if "dcf" not in done:  # a print newer than the run: rebuild it, the owner's assumptions kept
        attempt("dcf", lambda: (dcf_after_print(store, covered(store, root), today), True))
    if results:
        stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        store.begin()
        store.insert_one(
            "runs",
            {
                "job": DAILY,
                "started_at": stamp,
                "ended_at": stamp,
                "status": "ok" if len(finished) == len(results) else "partial",
                "detail_json": json.dumps(
                    {
                        "date": today.isoformat(),
                        "done": finished,
                        "results": results,
                        "seconds": seconds,
                    },
                    sort_keys=True,
                    default=str,
                ),
            },
        )
        store.commit()
    return {"done_earlier": sorted(done), **results}


def _commitments(
    store: KernelStore, ticker: str, period_end: str, writer: Writer, model: str | None
) -> dict[str, Any]:
    """Claims made in the quarter (one call, once per source set); failures are recorded."""
    from kernel import commitments

    try:
        return commitments.extract(
            store, ticker, period_end, lambda asked: writer(asked, ticker), model=model
        )
    except llm.LLMError as error:
        if store.in_transaction:
            store.rollback()
        if error.reason == "protected_window":
            return {"ticker": ticker, "period_end": period_end, "status": "skipped_protected"}
        reason = f"{type(error).__name__}: {str(error)[:200]}"
        return {"ticker": ticker, "period_end": period_end, "status": "failed", "reason": reason}
    except Exception as error:
        if store.in_transaction:
            store.rollback()
        reason = f"{type(error).__name__}: {str(error)[:200]}"
        return {"ticker": ticker, "period_end": period_end, "status": "failed", "reason": reason}


def prebrief_step(
    store: KernelStore, ticker: str, writer: Writer, today: dt.date, model: str | None, sec: bool
) -> dict[str, Any]:
    """The pre-earnings brief when it is due; an issuer's failure is recorded, not raised.
    A new holding lacks last year's filing for the coming quarter (it dates the print), and
    may lack any quarter at all, so those filings are fetched once."""
    from kernel import prebrief  # prebrief builds on this module

    try:
        found = prebrief.quarters(store, ticker)
        if sec and prebrief.schedule(store, ticker) is None:
            # With no quarter yet (a January fiscal year leaves the last quarter before the
            # loop's --since), a year and a month of filings gives both quarter and year-ago.
            since = found[2] if found else (today - dt.timedelta(days=400)).isoformat()
            with store.autocommit():
                for item in acquire.sec_filings(store, ticker=ticker, since=since):
                    if item.document_id is not None and not item.reused:
                        _extracted(store, item.document_id)
        return asdict(prebrief.write(store, ticker, writer, as_of=today, model=model))
    except llm.LLMError as error:
        if store.in_transaction:
            store.rollback()
        if error.reason == "protected_window":
            return asdict(prebrief.BriefResult(ticker, "skipped_protected"))
        reason = f"{type(error).__name__}: {str(error)[:200]}"
        return asdict(prebrief.BriefResult(ticker, "failed", reason=reason))
    except Exception as error:
        if store.in_transaction:
            store.rollback()
        reason = f"{type(error).__name__}: {str(error)[:200]}"
        return asdict(prebrief.BriefResult(ticker, "failed", reason=reason))


def covered(store: KernelStore, root: Path = thesis.DEFAULT_ROOT) -> list[str]:
    """Holdings, then every name on the kernel evaluation list: the names the loop reads
    (owner, 2026-11-29: evaluation-list names get readouts and briefs automatically). A name
    with no thesis file gets a readout with no rule verdicts. A thesis file alone does not add
    a name. A legacy share-class ticker (GOOG) reads as the kernel's (GOOGL)."""
    del root  # the list alone decides; kept so callers need not change
    held = store.portfolio_tickers()
    watched = {issuers.kernel_ticker(str(row["ticker"])) for row in store.owner_list("evaluation")}
    return held + sorted(watched - set(held))


def uncovered(store: KernelStore, root: Path = thesis.DEFAULT_ROOT) -> list[str]:
    """Names with a readout that the loop no longer reads (a sale, or a tracker gap)."""
    return sorted(set(store.artifact_tickers(KIND)) - set(covered(store, root)))


def coverage(
    store: KernelStore, *, since: str, root: Path = thesis.DEFAULT_ROOT
) -> list[dict[str, Any]]:
    """Per covered issuer and period: sources, the newest readout, hours from source to the
    first readout, and a newer draft the gate refused (``refused``: the readout shown is then
    an older one)."""
    out: list[dict[str, Any]] = []
    refused = {
        (str(r["ticker"]), str(r["period_end"])[:10]): r for r in store.refusals("readout", KIND)
    }
    for ticker in covered(store, root):
        issuer_id = store.issuer_id(ticker)
        if issuer_id is None:  # an evaluation-list name the loop has not reached yet
            out.append({"ticker": ticker, "period_end": None, "status": "no_source_yet"})
            continue
        newest: dict[str, Any] = {}  # each period's versions are listed newest first
        first: dict[str, Any] = {}
        for artifact in store.artifacts_for(issuer_id, KIND):
            end = str(artifact["period_end"])[:10]
            newest.setdefault(end, artifact)
            first[end] = artifact
        for period_end in due_periods(store, ticker, since) or [None]:
            row: dict[str, Any] = {"ticker": ticker, "period_end": period_end}
            if period_end is None:
                row["status"] = "no_source_yet"
                out.append(row)
                continue
            docs = [
                d
                for d in store.period_documents(issuer_id, period_end)
                if d["kind"] in SOURCE_KINDS
            ]
            row["sources"] = sorted({str(d["kind"]) for d in docs})
            # Arrival: SEC acceptance time when filed, else when the document was first fetched.
            times = [
                str(d["filed_at"] or d["fetched_at"])
                for d in docs
                if d["filed_at"] or d["fetched_at"]
            ]
            arrived = min(times, key=when, default=None)
            artifact = newest.get(period_end)
            row["readout"] = int(artifact["id"]) if artifact else None
            row["arrived_at"] = arrived
            if artifact and arrived:
                made = when(str(first[period_end]["created_at"]))
                row["hours_to_readout"] = round((made - when(arrived)).total_seconds() / 3600, 1)
            row["status"] = "readout" if artifact else "due"
            if (stuck := refused.get((ticker, period_end))) is not None:
                row["refused"] = {
                    "at": str(stuck["started_at"]),
                    "failures": json.loads(stuck["failures"] or "[]"),
                }
            out.append(row)
    return out


def when(text: str) -> dt.datetime:
    value = dt.datetime.fromisoformat(text.replace(" ", "T").replace("Z", "+00:00"))
    return value if value.tzinfo else value.replace(tzinfo=dt.UTC)
