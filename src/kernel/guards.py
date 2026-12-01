"""``thesis audit``: can each thesis guard fire on the facts the kernel holds?

``thesis.check`` judges one quarter. This module judges each rule, hard and soft, on the
issuer's last quarters (8 by default, 4 at least) and classifies it:

- ``parse_gap``: no value in most quarters, but the metric's wording is in the issuer's
  stored passages (or a stored metric label) for those quarters: the data exists, the
  extraction or mapping misses it. The match is shown.
- ``not_disclosed``: no value and no match: rewrite or drop the guard.
- ``unreachable``: it cannot fire, whatever the issuer reports: an AND rule over a metric
  that is never there, a rule the kernel cannot evaluate (unit, comparator, predicate), or a
  series that is stored but never per quarter, or never on the judged quarter ends.
- ``far_from_range``: the threshold lies farther outside the observed range than the range
  is wide. A heuristic: far from the range, never impossible. A ``universal_`` catastrophe
  guard (revenue decline below 0, operating loss) is a deliberate tail tripwire: ``ok``.
- ``always_breached``: every quarter with a value breaches, so it is probably mis-set.
- ``ok``.

No LLM: the search is SQLite FTS5 over stored passages. ``audit`` writes nothing; the
loop's daily duty ``record`` keeps the flagged rules as a ``guard_audit`` run, which the
company page shows, so a page view never re-judges eight quarters.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import operator
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, cast

from kernel import calc, dcf, facts, portfolio, thesis
from kernel.store import KernelStore

CLASSES = ("parse_gap", "not_disclosed", "unreachable", "far_from_range", "always_breached", "ok")
MIN_QUARTERS = 4
JOB = "guard_audit"  # the runs row the daily duty writes and the company page reads
MIN_WEIGHT_PCT = 0.5  # legacy position_guard: a smaller position is a rounding error
INDEX_FUNDS = frozenset({"VTI", "SPY", "VOO"})  # legacy: the passive sleeve is not a bet
SHALLOW_BEAR_PCT = 15.0  # legacy bear_lint: a shallower bear is listed there, not failed here
THESIS_DAYS = 90  # legacy THESIS_FRESHNESS_DAYS
# Legacy position_guard's advisory add_trigger: an add rung is a below-price rung near a buy
# verb in an open sizing intent, or an intent of an add kind. It never makes a name naked.
ADD_KINDS = frozenset({"add_rung", "buy_rung", "add_trigger"})
_RUNG = re.compile(r"(?:<=|<|≤|\bbelow\b)\s*\$\s*\d[\d,]*(?:\.\d+)?", re.IGNORECASE)
_BUY = re.compile(r"\b(?:add|buy|accumulate|scale)\b", re.IGNORECASE)
_NEAR = 80  # legacy _PROXIMITY_CHARS
NO_ADD_RUNG = "no add rung on file: a high-conviction position with no encoded buy pre-commitment"
TAIL = "universal_"  # catastrophe floors (revenue below 0, operating loss): far by design
_MERGE_DAYS = 20  # period ends this close are one fiscal quarter (52/53-week calendars)
_STRUCTURAL = ("not_ported", "malformed", "unit_mismatch", "unknown_comparator")
_NO_FORMULA = ("has no kernel formula", "no kernel formula for", " needs ")
_BREACH = {"lt": operator.lt, "gt": operator.gt, "le": operator.le, "ge": operator.ge}
_BREACH |= {"lte": operator.le, "gte": operator.ge}  # thesis.py accepts both spellings
_FILLER = {
    "a", "an", "and", "as", "at", "the", "of", "on", "or", "in", "by", "per", "for", "to", "vs", "each",
    "yoy", "qoq", "change", "growth", "decel", "deceleration", "acceleration", "annualized",
    "consolidated", "total", "trajectory", "bps", "pp", "percent", "millions", "billions",
}  # fmt: skip


@dataclass(frozen=True)
class Hit:
    """Stored text or a stored metric that names the guard's metric."""

    ref: str  # p<passage id> or a metric key
    where: str  # document kind and period, or "stored metric"
    text: str


@dataclass(frozen=True)
class Audit:
    ticker: str
    rule_id: str
    soft: bool
    metric: str
    comparator: str
    threshold: float
    unit: str
    quarters: tuple[str, ...]  # judged quarter ends, newest first
    statuses: tuple[str, ...]
    values: tuple[float | None, ...]  # in the rule's unit, per quarter
    cannot: dict[str, int]  # cannot_judge reasons and how many quarters each
    verdict: str
    why: str
    hits: tuple[Hit, ...] = ()
    children: tuple[Audit, ...] = ()

    @property
    def with_value(self) -> int:
        return sum(value is not None for value in self.values)

    @property
    def observed(self) -> tuple[float, float, float] | None:
        """(min, max, last) of the values, or None."""
        got = [value for value in self.values if value is not None]
        return (min(got), max(got), got[0]) if got else None


def quarter_ends(store: KernelStore, ticker: str, count: int) -> list[str]:
    """The issuer's last ``count`` fiscal quarter ends with admitted single-quarter facts.
    Ends within a few days are one quarter; the end most facts use stands for it."""
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return []
    today = dt.date.today().isoformat()
    clusters: list[list[tuple[str, int]]] = []
    for end, used in store.quarter_ends(issuer_id):
        if end > today:
            continue
        day = dt.date.fromisoformat(end)
        if clusters and (dt.date.fromisoformat(clusters[-1][-1][0]) - day).days <= _MERGE_DAYS:
            clusters[-1].append((end, used))
        else:
            clusters.append([(end, used)])
    return [max(cluster, key=lambda item: item[1])[0] for cluster in clusters[:count]]


def audit(
    store: KernelStore, ticker: str, owner: thesis.Thesis | None, quarters: int = 8
) -> list[Audit]:
    """Every rule of ``owner`` judged on the issuer's last ``quarters`` quarters."""
    issuer_id = store.issuer_id(ticker)
    if owner is None or issuer_id is None:
        return []
    ends = quarter_ends(store, ticker, max(quarters, MIN_QUARTERS))
    mapping = thesis.rule_map()

    def labels(name: str) -> list[str]:
        return store.metric_keys(issuer_id, name)

    out: list[Audit] = []
    for rule in owner.rules.values():
        if not rule.children:
            found = thesis.spec(rule, ticker, mapping, labels)
            out.append(_simple(store, ticker, rule, found, ends, quarters))
            continue
        specs = [thesis.spec(child, ticker, mapping, labels) for child in rule.children]
        children = tuple(
            _simple(store, ticker, child, found, ends, quarters)
            for child, found in zip(rule.children, specs, strict=True)
        )
        verdicts = [thesis.judge_compound(store, ticker, rule, end, specs) for end in ends]
        out.append(_compound(ticker, rule, ends, verdicts, children))
    return out


def _base(
    ticker: str, rule: thesis.Rule, ends: Sequence[str], verdicts: Sequence[thesis.Verdict]
) -> Audit:
    cannot = Counter(v.reason[:120] for v in verdicts if v.status == "cannot_judge")
    return Audit(
        ticker, rule.rule_id, rule.soft, rule.kpi_name, rule.comparator, rule.threshold,
        rule.unit, tuple(ends), tuple(v.status for v in verdicts),
        tuple(v.value for v in verdicts), dict(cannot.most_common()), "ok", "",
    )  # fmt: skip


def _missing_limit(ends: Sequence[str], quarters: int) -> int:
    """Quarters without a value that make a rule unavailable: 6 of 8, or all when fewer."""
    wanted = max(quarters, MIN_QUARTERS)
    return math.ceil(0.75 * wanted) if len(ends) >= wanted else len(ends)


def _simple(
    store: KernelStore,
    ticker: str,
    rule: thesis.Rule,
    found: dict[str, str],
    ends: Sequence[str],
    quarters: int,
) -> Audit:
    verdicts = [thesis.judge(store, ticker, rule, end, found) for end in ends]
    got = _base(ticker, rule, ends, verdicts)
    reasons = list(got.cannot)
    structural = next(
        (
            r
            for r in reasons
            if r.startswith(_STRUCTURAL)
            or (r.startswith("not_reported") and any(t in r for t in _NO_FORMULA))
        ),
        None,
    )
    if structural is not None or rule.unported or rule.malformed:
        why = structural or f"not_ported: {rule.unported or rule.malformed}"
        return _set(got, "unreachable", f"the kernel cannot evaluate it: {why}")
    if not ends:
        return _set(got, "not_disclosed", "no quarter with facts on file")
    if len(ends) - got.with_value >= _missing_limit(ends, quarters):
        series = _series_problem(store, ticker, found, ends, got)
        if series is not None:
            return _set(got, "unreachable", series)
        hits = search(store, ticker, rule, found, ends)
        noun = f"no value in {len(ends) - got.with_value} of {len(ends)} quarters"
        top = f" ({reasons[0]})" if reasons else ""
        if hits:
            return _set(got, "parse_gap", f"{noun}{top}; the wording is stored", hits)
        return _set(got, "not_disclosed", f"{noun}{top}; no stored passage names it")
    compare = _BREACH.get(rule.comparator)
    values = [value for value in got.values if value is not None]
    if compare is not None and len(values) >= 2 and all(compare(v, rule.threshold) for v in values):
        why = f"breaches in all {len(values)} quarters with a value"
        if rule.threshold and max(abs(v) for v in values) < abs(rule.threshold) * 1e-3:
            why += (
                f"; the values are under 1/1000 of {rule.threshold:g}: likely a unit scale mismatch"
            )
        return _set(got, "always_breached", why)
    observed = got.observed
    if observed is not None and len(values) >= 2:
        low, high, _ = observed
        span = high - low
        gap = low - rule.threshold if rule.threshold < low else rule.threshold - high
        if gap > 0 and gap > span and rule.rule_id.startswith(TAIL):
            return _set(got, "ok", "a universal tail guard: far from the range by design")
        if gap > 0 and gap > span:
            return _set(
                got,
                "far_from_range",
                f"threshold {rule.threshold:g} is {gap:.3g} outside the {len(ends)}-quarter "
                f"range {low:.3g} to {high:.3g} (span {span:.3g})",
            )
    return got


def _compound(
    ticker: str,
    rule: thesis.Rule,
    ends: Sequence[str],
    verdicts: Sequence[thesis.Verdict],
    children: tuple[Audit, ...],
) -> Audit:
    got = _base(ticker, rule, ends, verdicts)
    got = replace(got, children=children)
    if rule.unported or rule.malformed:
        return _set(
            got, "unreachable", f"the kernel cannot evaluate it: {rule.unported or rule.malformed}"
        )
    absent = [
        child
        for child in children
        if child.verdict in ("parse_gap", "not_disclosed", "unreachable")
    ]
    if absent and (rule.op == "and" or len(absent) == len(children)):
        rank = ("unreachable", "parse_gap", "not_disclosed")
        first = min(absent, key=lambda child: rank.index(child.verdict))
        hits = tuple(hit for child in absent for hit in child.hits)
        if rule.op == "and" and len(absent) < len(children):
            why = (
                f"AND needs {first.metric or first.rule_id}, which is {first.verdict}: {first.why}"
            )
            return _set(got, "unreachable", why, hits)
        return _set(got, first.verdict, f"no part has a value: {first.why}", hits)
    judged = [status for status in got.statuses if status != "cannot_judge"]
    if len(judged) >= 2 and all(status == "watch" for status in judged):
        return _set(got, "always_breached", f"fires in all {len(judged)} judged quarters")
    return got


def _set(got: Audit, verdict: str, why: str, hits: Sequence[Hit] = ()) -> Audit:
    return replace(got, verdict=verdict, why=why, hits=tuple(hits))


def _inputs(found: dict[str, str]) -> list[str]:
    if "fact" in found:
        return [found["fact"]]
    formula = calc.formula(found["calc"]) if "calc" in found else None
    return list(formula.inputs) if formula else []


def _window(ends: Sequence[str]) -> tuple[str, str]:
    pad = dt.timedelta(days=_MERGE_DAYS)
    first = dt.date.fromisoformat(ends[-1]) - pad
    return first.isoformat(), (dt.date.fromisoformat(ends[0]) + pad).isoformat()


def _quarterly(store: KernelStore, ticker: str, metric: str, ends: Sequence[str]) -> list[str]:
    """The undimensioned single quarters of ``metric`` in the judged window, oldest first."""
    first, last = _window(ends)
    stored = calc.series(store, ticker, metric)
    return sorted(
        e[:10] for e, kind in stored if kind and kind[0] == "Q" and first <= e[:10] <= last
    )


def _series_problem(
    store: KernelStore, ticker: str, found: dict[str, str], ends: Sequence[str], got: Audit
) -> str | None:
    """Why a mapped series never gives the rule a value, when the series itself is stored."""
    inputs = _inputs(found)
    windows = [_quarterly(store, ticker, metric, ends) for metric in inputs]
    for metric in inputs:
        stored = facts.get(store, ticker, [metric]).facts
        if stored and not any(fact.dims == "{}" for fact in stored):
            dims = sorted({fact.dims for fact in stored})[0]
            return (
                f"{metric} is stored only with dimensions {dims}; the rule reads the plain figure"
            )
        kinds = sorted({fact.period_type or "?" for fact in stored if fact.dims == "{}"})
        if kinds and not any(kind.startswith("Q") for kind in kinds):
            return f"{metric} is stored only as {'/'.join(kinds)} periods, never per quarter"
    if got.with_value or not inputs or any(len(quarterly) < 2 for quarterly in windows):
        return None
    metric, quarterly = inputs[0], windows[0]
    if not {end[:10] for end in ends} & set(quarterly):
        shown = ", ".join(quarterly[-3:])
        return f"{metric} has {len(quarterly)} quarters ({shown}), none on the judged quarter ends"
    reason = next(iter(got.cannot), "no value")
    return f"every input has 2+ quarters, but every quarter gives {reason}"


def terms(name: str) -> list[str]:
    """The words that name a metric: no parentheticals, units or change words."""
    core = re.sub(r"\([^)]*\)?", " ", name.split(" [legacy")[0])
    return [w for w in re.findall(r"[a-z0-9]+", core.lower()) if w not in _FILLER]


def search(
    store: KernelStore,
    ticker: str,
    rule: thesis.Rule,
    found: dict[str, str],
    ends: Sequence[str],
) -> list[Hit]:
    """Passages of the issuer's documents for the judged quarters, and stored metric labels,
    that name the rule's metric. FTS5 NEAR over the name's words; no LLM."""
    issuer_id = store.issuer_id(ticker)
    names = [n for n in rule.kpi_name.split(", ") if n] or [rule.rule_id]
    if issuer_id is None or not ends:
        return []
    first, last = _window(ends)
    own = set(_inputs(found))
    hits: list[Hit] = []
    for name in names:
        words = terms(name)
        if not words:
            continue
        # every word near each other; else, for 4+ words, all but one (a name with a word
        # the issuer does not use, such as "Net Revenue Retention Rate" for "net retention rate")
        tries = [words] + (
            [words[:i] + words[i + 1 :] for i in range(len(words))] if len(words) > 3 else []
        )
        for chosen in tries:
            quoted = " ".join(f'"{w}"' for w in chosen)
            match = f"NEAR({quoted}, 8)" if len(chosen) > 1 else quoted
            rows = store.search_issuer_passages(match, issuer_id, first, last)
            hits += [
                Hit(
                    f"p{row['id']}",
                    f"{row['doc_kind']} {row['doc_period_end']}",
                    _snippet(str(row["text"]), max(chosen, key=len)),
                )
                for row in rows
            ]
            if rows:
                break
        for key, label in store.metric_labels(issuer_id, ""):
            named = set(re.findall(r"[a-z0-9]+", label.lower()))
            if key in own or not named.issuperset(words):
                continue
            stored = _quarterly(store, ticker, key, ends)
            if stored:  # a stored metric the rule does not read, with figures in the window
                hits.append(Hit(key, f"stored metric, {len(stored)} quarters", label))
    return hits[:4]


def _snippet(text: str, word: str) -> str:
    flat = " ".join(text.split())
    at = max(flat.lower().find(word), 0)
    start = max(at - 60, 0)
    return ("…" if start else "") + flat[start : at + 120] + ("…" if at + 120 < len(flat) else "")


def audit_all(
    store: KernelStore, tickers: Sequence[str], root: Path, quarters: int = 8
) -> list[Audit]:
    return [
        found
        for ticker in tickers
        for found in audit(store, ticker, thesis.get(ticker, root), quarters)
    ]


def naked(
    store: KernelStore,
    tickers: Sequence[str],
    root: Path,
    audits: Sequence[Audit],
    today: dt.date | None = None,
) -> dict[str, str]:
    """Legacy morning stage 0h, the naked-position gate (``src/position_guard.py``). Each
    held name of ``tickers`` (at least ``MIN_WEIGHT_PCT`` of the book when the book has
    weights; never cash or an index fund) needs all three; the result names each failure:

    (a) a downside guard. Legacy passed any non-empty rule list; here a guard counts only
        when the audit classes it ``ok``.
    (b) a realistic bear (legacy ``bear_lint``): the latest DCF run's bear value is below the
        price. Less than ``SHALLOW_BEAR_PCT`` below still passes, as in legacy.
    (c) a thesis updated or judged within ``THESIS_DAYS``: the newer of the thesis file's
        ``last_updated`` and the latest stored thesis verdict (legacy read its evaluator's
        stamp)."""
    today = today or dt.date.today()
    held = _held(store)
    out: dict[str, str] = {}
    for ticker in [t.upper() for t in tickers if t.upper() in held]:
        checks = (
            _downside(ticker, root, audits),
            _bear(store, ticker),
            _age(store, ticker, root, today),
        )
        if failed := [why for why in checks if why]:
            out[ticker] = "; ".join(failed)
    return out


def _held(store: KernelStore) -> set[str]:
    """Held names of at least ``MIN_WEIGHT_PCT`` of the book (every portfolio name when the
    book has no weights), never cash or an index fund."""
    weights = portfolio.book(store)["weights"]
    held = (
        {t for t, r in weights.items() if float(r["value"] or 0.0) * 100 >= MIN_WEIGHT_PCT}
        if weights
        else set(store.portfolio_tickers())
    )
    return held - portfolio.CASH_LIKE - INDEX_FUNDS


def no_add_rung(store: KernelStore, tickers: Sequence[str]) -> dict[str, str]:
    """Legacy ``position_guard`` advisory ``add_trigger``: each held name of ``tickers`` whose
    open position entry has high conviction (``high``, or 4 or 5 on the 1-5 intent scale) and
    no open add rung. Advisory only: it is never a naked-position failure."""
    held, out = _held(store), dict[str, str]()
    for ticker in [t.upper() for t in tickers if t.upper() in held]:
        issuer = store.issuer_id(ticker)
        rows = store.journal(issuer_id=issuer, status="open") if issuer is not None else []
        details = [(r, cast(dict[str, Any], json.loads(r["detail_json"] or "{}"))) for r in rows]
        level = next((str(d.get("entry_conviction") or "") for r, d in details
                      if r["kind"] == "position"), "").strip().lower()  # fmt: skip
        if level != "high" and not (_float(level) or 0.0) >= 4:
            continue
        intents = [(str(r["body"] or ""), d) for r, d in details if r["kind"] == "intent"]
        if not any(d.get("intent_kind") in ADD_KINDS or _rung(body) for body, d in intents):
            out[ticker] = NO_ADD_RUNG
    return out


def _float(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


def _rung(text: str) -> bool:
    """A below-price rung within ``_NEAR`` characters of a buy verb, as legacy parsed it."""
    buys = [m.start() for m in _BUY.finditer(text)]
    return any(abs(r.start() - b) <= _NEAR for r in _RUNG.finditer(text) for b in buys)


def _downside(ticker: str, root: Path, audits: Sequence[Audit]) -> str | None:
    own = [a for a in audits if a.ticker == ticker]
    if thesis.get(ticker, root) is None:
        return "no thesis file"
    if not own:
        return "the thesis file states no guard"
    if all(a.verdict != "ok" for a in own):
        counts = Counter(a.verdict for a in own)
        shown = ", ".join(f"{counts[name]} {name}" for name in CLASSES if counts[name])
        return f"no guard is ok ({shown})"
    return None


def _bear(store: KernelStore, ticker: str) -> str | None:
    run = dcf.latest(store, ticker)
    if run is None:
        return "no bear case: no DCF run on file"
    detail = cast(dict[str, Any], json.loads(run["detail_json"] or "{}"))
    scenarios = cast(dict[str, dict[str, object]], detail.get("scenarios") or {})
    bear = scenarios.get("bear", {}).get("value_per_share")
    if not isinstance(bear, int | float):
        return f"no bear case in DCF run [s:{run['id']}]"
    quote = store.series(f"price:{ticker}", latest_only=True)
    inputs = cast(dict[str, object], detail.get("inputs") or {})
    price: object = quote[0]["value"] if quote else inputs.get("price")
    if not isinstance(price, int | float) or price <= 0:
        return f"no price to test the bear case of DCF run [s:{run['id']}]"
    if bear >= price:
        return f"bear case {bear:,.2f} is at or above the price {price:,.2f} [s:{run['id']}]"
    return None  # a shallow bear (less than SHALLOW_BEAR_PCT below) passes, as in legacy


def _age(store: KernelStore, ticker: str, root: Path, today: dt.date) -> str | None:
    found = thesis.get(ticker, root)
    stated = str(found.document.get("last_updated") or "")[:10] if found else ""
    issuer = store.issuer_id(ticker)
    judged = (store.last_thesis_check(issuer) or "")[:10] if issuer is not None else ""
    dates = [d for d in (stated, judged) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)]
    if not dates:
        return "no thesis date on file"
    days = (today - dt.date.fromisoformat(max(dates))).days
    if days > THESIS_DAYS:
        return f"thesis stale: last updated or judged {max(dates)}, {days} days ago"
    return None


def record(store: KernelStore, tickers: Sequence[str], root: Path) -> dict[str, str]:
    """The loop's daily duty: audit ``tickers`` and keep the flagged rules and the naked
    held names (and the advisory ``no_add_rung`` names) as a ``JOB`` run. Returns
    ``<ticker>:<rule>`` -> class for each flagged rule, ``<ticker>:naked`` -> why for each naked
    held name and ``<ticker>:add_rung`` -> the advisory."""
    audits = audit_all(store, tickers, root)
    found = [a for a in audits if a.verdict != "ok"]
    bare = naked(store, tickers, root, audits)
    advisory = no_add_rung(store, tickers)
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    detail = {"tickers": list(tickers), "flagged": [asdict(a) for a in found], "naked": bare}
    detail["no_add_rung"] = advisory
    own = not store.in_transaction
    if own:
        store.begin()
    store.insert_one(
        "runs",
        {"job": JOB, "started_at": stamp, "ended_at": stamp, "status": "ok",
         "detail_json": json.dumps(detail, sort_keys=True)},
    )  # fmt: skip
    if own:
        store.commit()
    flagged = {f"{a.ticker}:{a.rule_id}": a.verdict for a in found}
    return (
        flagged
        | {f"{ticker}:naked": why for ticker, why in bare.items()}
        | {f"{ticker}:add_rung": why for ticker, why in advisory.items()}
    )


def _number(value: float | None) -> str:
    return "—" if value is None else f"{value:.4g}"


def table(
    audits: Sequence[Audit],
    bare: Mapping[str, str] | None = None,
    advisory: Mapping[str, str] | None = None,
) -> str:
    """A readable table: one line per rule, then the evidence of each flagged rule; last,
    the naked held names (``naked``) and the advisory ones (``no_add_rung``)."""
    lines = [
        f"{'Ticker':<6} {'Rule':<44} {'Class':<15} {'Values':<7} {'Min/Max/Last vs threshold':<34} Why"
    ]
    for item in audits:
        seen = item.observed
        span = "/".join(_number(v) for v in seen) if seen else "—"
        against = f"{span} {item.comparator} {item.threshold:g} {item.unit}"
        lines.append(
            f"{item.ticker:<6} {item.rule_id[:44]:<44} {item.verdict:<15} "
            f"{item.with_value}/{len(item.quarters):<5} {against[:34]:<34} {item.why}"
        )
        for hit in item.hits:
            lines.append(f"{'':<6}   found {hit.ref} ({hit.where}): {hit.text[:160]}")
    counts = Counter(item.verdict for item in audits)
    lines.append("Totals: " + ", ".join(f"{name} {counts.get(name, 0)}" for name in CLASSES))
    lines += [f"Naked position: {ticker}: {why}" for ticker, why in sorted((bare or {}).items())]
    lines += [f"Advisory: {ticker}: {why}" for ticker, why in sorted((advisory or {}).items())]
    return "\n".join(lines)
