"""``thesis.get`` and ``thesis.check``: the owner's break rules, and their verdicts in code.

The thesis files stay where they are (spec: they are not moved into the kernel
database). A readout cites a rule threshold as ``[t:<rule_id>]``. ``thesis_rules.json``
maps each rule to a fact or a ``calc`` formula; ``check`` judges every rule and stores
the verdicts in ``thesis_checks``, so the readout reports verdicts instead of deciding them.

When a judged quarter's release discloses one-time items (an ``ex_items:`` figure), the rule
is judged twice: as reported (``<rule_id>``) and excluding the items (``<rule_id>@ex_items``).
The owner wants both bases stated; neither is picked.

The holdings folder is ``$KERNEL_THESIS_ROOT`` when set (the scheduled wrappers set it to
``<kernel home>/holdings`` when that exists, else the clone's ``micro_thesis/holdings``), else ``micro_thesis/holdings`` under the working
directory. Every reader of thesis files defaults to ``DEFAULT_ROOT``, so one variable moves all.
"""

from __future__ import annotations

import datetime as dt
import functools
import hashlib
import json
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from importlib import resources
from pathlib import Path
from typing import Any, cast

from kernel import calc, facts, issuers
from kernel.store import KernelStore

DEFAULT_ROOT = Path(os.environ.get("KERNEL_THESIS_ROOT") or "micro_thesis/holdings")
PROSE = "soft_prose_"  # a prose-only soft rule (FRVO): shown as cannot_judge, never dropped
EX_ITEMS_BASIS = "@ex_items"  # the verdict line of a rule judged excluding one-time items


@dataclass(frozen=True)
class Rule:
    rule_id: str
    kpi_name: str
    comparator: str
    threshold: float
    unit: str
    consecutive_periods: int
    narrative: str
    # The owner's ``metric_expression`` (for example ``{"operation": "ttm_fcf_margin"}``);
    # when present it decides the calculation, ahead of ``thesis_rules.json``.
    expression: dict[str, Any] | None = None
    soft: bool = False  # a ``break_rules_soft`` watch signal: it never breaks the thesis
    unported: str | None = None  # a soft predicate the kernel cannot evaluate yet
    malformed: str | None = None  # a soft predicate legacy would refuse (legacy UNRESOLVED)
    op: str = ""  # a compound soft rule: "and" or "or" over ``children``
    children: tuple[Rule, ...] = ()


@dataclass(frozen=True)
class Thesis:
    ticker: str
    sha256: str
    document: dict[str, Any]
    rules: dict[str, Rule] = field(default_factory=dict[str, Rule])


def get(ticker: str, root: Path = DEFAULT_ROOT) -> Thesis | None:
    path = root / f"{issuers.thesis_file(ticker)}.json"
    if not path.is_file():
        return None
    raw = path.read_bytes()
    loaded: object = json.loads(raw)
    if not isinstance(loaded, dict):
        raise ValueError(f"{path}: thesis file is not a JSON object")
    document = cast(dict[str, Any], loaded)
    rules: dict[str, Rule] = {}
    for key in ("break_rules", "business_model_rules", "break_rules_soft"):
        entries: object = document.get(key)
        if not isinstance(entries, list):
            continue
        for entry in cast(list[object], entries):
            soft = key == "break_rules_soft"
            if soft and isinstance(entry, str) and entry.strip():
                prose = len([r for r in rules.values() if r.rule_id.startswith(PROSE)]) + 1
                rule = Rule(
                    rule_id=f"{PROSE}{prose}",
                    kpi_name="",
                    comparator="",
                    threshold=0.0,
                    unit="",
                    consecutive_periods=1,
                    narrative=entry.strip(),
                    soft=True,
                    unported="prose soft rule: it states no predicate the kernel can judge",
                )
                rules[rule.rule_id] = rule
                continue
            if not isinstance(entry, dict):
                continue
            item = cast(dict[str, Any], entry)
            if "predicate" in item and soft:
                rule = _soft_predicate(item)
            elif "rule_id" in item and isinstance(item.get("threshold"), int | float):
                rule = Rule(
                    rule_id=str(item["rule_id"]),
                    kpi_name=str(item.get("kpi_name", "")),
                    comparator=str(item.get("comparator", "")),
                    threshold=float(item["threshold"]),
                    unit=str(item.get("unit", "")),
                    consecutive_periods=int(item.get("consecutive_periods") or 1),
                    narrative=str(item.get("narrative", "")),
                    expression=cast(dict[str, Any], item["metric_expression"])
                    if isinstance(item.get("metric_expression"), dict)
                    else None,
                    soft=soft,
                )
            else:
                continue
            if rule is not None:
                rules[rule.rule_id] = rule
    return Thesis(ticker.upper(), hashlib.sha256(raw).hexdigest(), document, rules)


def _soft_predicate(item: dict[str, Any]) -> Rule | None:
    """A legacy soft rule (``{"name", "predicate": {"type", "params"}}``).

    Every predicate type the holdings use is judged with legacy semantics
    (src/compute/soft_rule_evaluator.py): ``metric_threshold``, ``series_below``,
    ``series_above``, ``series_decel``, ``trajectory`` and ``compound``. Its calculation
    becomes an expression tree that ``spec`` turns into a calc formula. ``ratio_breach``,
    which no holding uses, stays visible as ``cannot_judge``.
    """
    name = item.get("name") or item.get("rule_id")
    predicate: object = item.get("predicate")
    if not name or not isinstance(predicate, dict):
        return None
    narrative = str(item.get("description") or item.get("narrative") or "")
    return _predicate(str(name), cast(dict[str, Any], predicate), narrative)


_SYMBOLS = {"<": "lt", "<=": "le", ">": "gt", ">=": "ge"}
_SOFT_COMPARATORS = ("lt", "le", "gt", "ge")


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _whole(value: object, default: int) -> int | None:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _series_unit(metric: str) -> str:
    """Legacy series predicates compare the stored figure, which carries no unit in the
    rule: a ``(millions)`` metric is counted in millions, anything else is a percentage."""
    return "millions" if "(millions)" in metric.lower() else "percent"


def _predicate(name: str, shape: dict[str, Any], narrative: str) -> Rule:
    params_obj: object = shape.get("params")
    params = cast(dict[str, Any], params_obj) if isinstance(params_obj, dict) else {}
    kind = str(shape.get("type", ""))
    base = Rule(name, "", "", 0.0, "percent", 1, narrative, soft=True)
    if kind == "compound":
        op = str(params.get("op", "")).lower()
        raw: object = params.get("predicates")
        entries = cast(list[object], raw) if isinstance(raw, list) else []
        children = tuple(
            _predicate(f"{name}.{index + 1}", cast(dict[str, Any], entry), "")
            for index, entry in enumerate(entries)
            if isinstance(entry, dict)
        )
        if op not in ("and", "or") or not entries or len(children) != len(entries):
            return replace(base, malformed="compound needs op and/or over predicate objects")
        unported = next((child.unported for child in children if child.unported), None)
        return replace(
            base,
            comparator=op,
            op=op,
            children=children,
            unported=unported,
            kpi_name=f" {op} ".join(child.kpi_name for child in children),
        )
    source = str(params.get("source") or ("kpi" if kind == "trajectory" else "financial"))
    derived = str(params.get("derived") or "level")
    metric = str(params.get("kpi_name" if kind == "trajectory" else "metric") or "")
    leaf: dict[str, Any] = {"operation": "level", "name": metric, "source": source}
    if derived == "delta":
        leaf = {"operation": "delta", "input": leaf}
    # legacy: series predicates must state periods; metric_threshold defaults to one quarter
    periods = _whole(params.get("periods"), 1 if kind in ("metric_threshold", "trajectory") else 0)
    if kind in ("series_below", "series_above", "series_decel", "trajectory"):
        threshold = _number(params.get("threshold_bps" if kind == "series_decel" else "threshold"))
        if not metric or derived not in ("level", "delta") or threshold is None:
            return replace(base, malformed=f"{kind} needs a metric, a threshold and level/delta")
        if periods is None or periods < 1:
            return replace(base, malformed=f"{kind} periods must be a whole number >= 1")
        rule = replace(base, kpi_name=metric, threshold=threshold, consecutive_periods=periods)
        if kind == "series_decel":  # every quarter's growth slowed by at least the threshold
            expression = {"operation": "yoy_decel_bps", "input": leaf}
            return replace(rule, comparator="ge", unit="bps", expression=expression)
        if kind != "trajectory":
            comparator = "lt" if kind == "series_below" else "gt"
            return replace(rule, comparator=comparator, unit=_series_unit(metric), expression=leaf)
        comparator = str(params.get("comparator", "")).lower()
        lookback = _whole(params.get("lookback_prints"), 4)
        horizon = _whole(params.get("horizon_prints"), 2)
        if comparator not in _SOFT_COMPARATORS or not lookback or not horizon:
            return replace(base, malformed="trajectory needs a comparator and whole prints")
        if lookback < 3 or horizon < 1:
            return replace(base, malformed="trajectory needs lookback >= 3 and horizon >= 1")
        expression = {
            "operation": "trend",
            "input": leaf,
            "lookback": lookback,
            "horizon": horizon,
            "high": comparator in ("gt", "ge"),
        }
        return replace(
            rule,
            comparator=comparator,
            consecutive_periods=1,
            unit=_series_unit(metric),
            expression=expression,
        )
    if kind == "metric_threshold":
        expression_obj: object = params.get("expression")
        comparator = str(params.get("comparator", ""))
        comparator = _SYMBOLS.get(comparator, comparator)
        threshold = _number(params.get("threshold"))
        if (
            not isinstance(expression_obj, dict)
            or comparator not in _SOFT_COMPARATORS
            or threshold is None
            or periods is None
            or not 1 <= periods <= 12
        ):
            return replace(
                base, malformed="metric_threshold needs an expression, lt/le/gt/ge, 1-12 periods"
            )
        expression = cast(dict[str, Any], expression_obj)
        return replace(
            base,
            kpi_name=_leaf_names(expression) or name,
            comparator=comparator,
            threshold=threshold,
            unit=str(params.get("unit") or "percent"),
            consecutive_periods=periods,
            expression=expression,
        )
    return replace(base, unported=f"soft predicate {kind} is not ported to the kernel yet")


def _leaf_names(expression: dict[str, Any]) -> str:
    """The metric names an expression reads, for display."""
    if expression.get("operation", "level") == "level":
        return str(expression.get("name") or "")
    names = [
        _leaf_names(cast(dict[str, Any], part))
        for key in ("input", "numerator", "denominator", "left", "right")
        if isinstance(part := expression.get(key), dict)
    ]
    return ", ".join(name for name in names if name)


# --- thesis.check: rule verdicts judged in code -------------------------------------------

# met: the line holds. watch: legacy WARN (some, not all, quarters breach) or a fired soft
# rule. broken: every quarter breaches a break rule. cannot_judge: legacy UNRESOLVED.
STATUSES = ("met", "watch", "broken", "cannot_judge")
CASE = "case"  # the holding-level rollup line in thesis_checks: intact, pressured or broken
UNPORTED_NOTE = "soft rules not ported"
_COMPARE: dict[str, Callable[[float, float], bool]] = {
    "lt": lambda value, threshold: value < threshold,
    "gt": lambda value, threshold: value > threshold,
    "le": lambda value, threshold: value <= threshold,
    "ge": lambda value, threshold: value >= threshold,
    "lte": lambda value, threshold: value <= threshold,
    "gte": lambda value, threshold: value >= threshold,
}
# Legacy src/models/unit_convert.py: two families. Money and counts rescale by powers of
# ten (kernel values are in units); proportions share a ratio base (pp reads as percent).
_MAGNITUDE = {"actual": 1.0, "thousands": 1e3, "millions": 1e6, "billions": 1e9}
# ``percent_decel`` (KVYO) is a percent of growth slowdown, so it reads as percent.
_PROPORTION = {"ratio": 1.0, "percent": 0.01, "percent_decel": 0.01, "pp": 0.01, "bps": 0.0001}


def convert(value: float, value_unit: str | None, rule_unit: str) -> float | None:
    """``value`` in the rule's unit, or None across families (a level against a rate)."""
    if rule_unit in _PROPORTION:
        if value_unit not in _PROPORTION:
            return None
        return value * _PROPORTION[value_unit] / _PROPORTION[rule_unit]
    if rule_unit in _MAGNITUDE:
        if value_unit in _PROPORTION:
            return None
        # A carried legacy figure can be stored in millions (unit "millions"); any other
        # money or count unit (USD, count) is in units.
        return value * _MAGNITUDE.get(value_unit or "", 1.0) / _MAGNITUDE[rule_unit]
    return None


Reading = tuple[float, int, float]  # value, fact id, half the last shown digit


@dataclass(frozen=True)
class Verdict:
    rule_id: str
    status: str
    reason: str
    period_end: str
    period_type: str | None
    value: float | None
    unit: str | None
    source: str
    note: str | None = None
    quarters: tuple[
        tuple[str, str, float, int], ...
    ] = ()  # (end, type, value, fact id), newest first

    @property
    def fact_ids(self) -> list[int]:
        return [fact_id for *_, fact_id in self.quarters]


@functools.cache  # a packaged file: read once per process; callers only read it
def rule_map() -> dict[str, dict[str, dict[str, str]]]:
    text = resources.files("kernel").joinpath("thesis_rules.json").read_text("utf-8")
    loaded = cast(dict[str, Any], json.loads(text))
    return {
        key: cast(dict[str, dict[str, str]], value)
        for key, value in loaded.items()
        if key != "_doc"
    }


# The owner's metric_expression operations the kernel computes, as calc formulas.
_EXPRESSIONS = {"ttm_fcf_margin": "ttm_fcf_margin@1", "fcf_margin": "fcf_margin@1"}


def spec(
    rule: Rule,
    ticker: str,
    mapping: dict[str, dict[str, dict[str, str]]],
    labels: Callable[[str], Sequence[str]] = lambda _: (),
) -> dict[str, str]:
    """How to judge ``rule``: its kpi_name in the issuer section, then in '*', then a kernel
    metric whose label is the kpi_name (``labels`` looks it up), else nothing. A soft rule's
    expression resolves each metric name it reads the same way, then becomes a formula."""
    if rule.soft and rule.expression is not None:  # a legacy soft predicate's calculation
        compiled = _compile(rule.expression, ticker, mapping, labels)
        if isinstance(compiled, str):
            return {"cannot": compiled}
        kind, target = compiled
        if kind == "calc" and calc.formula(target) is None:
            return {"cannot": f"no kernel formula for {target}"}
        note = _NOTES.get(str(rule.expression.get("operation", "")))
        return {kind: target, "note": note} if note else {kind: target}
    mapped = _mapped(rule.kpi_name, ticker, mapping, labels)
    operation = str((rule.expression or {}).get("operation", ""))
    if operation in _EXPRESSIONS:
        return {"calc": _EXPRESSIONS[operation], "note": f"owner metric_expression {operation}"}
    if rule.expression is not None and operation != "level":
        return {"cannot": f"owner metric_expression {operation} has no kernel formula yet"}
    return mapped


_NOTES = {
    "yoy_pp": "change from a year earlier",
    "delta": "change from the quarter before",
    "yoy_decel_bps": "slowdown in year-over-year growth from the quarter before",
    "trend": "projected on a straight line through recent quarters",
}


def _mapped(
    kpi_name: str,
    ticker: str,
    mapping: dict[str, dict[str, dict[str, str]]],
    labels: Callable[[str], Sequence[str]],
) -> dict[str, str]:
    name = kpi_name.strip().lower()
    mapped = mapping.get(ticker.upper(), {}).get(name) or mapping["*"].get(name) or {}
    if not mapped and name:
        keys = labels(kpi_name)
        mapped = {"fact": keys[0]} if len(keys) == 1 else {}
    return mapped


def population(dimensions: dict[str, Any]) -> str:
    """A required source population as ``key=value`` pairs, the form ``thesis_rules.json``
    states it in (``"population"``) when a kernel metric is that population."""
    return ",".join(f"{key}={dimensions[key]}" for key in sorted(dimensions))


def _compile(
    expression: dict[str, Any],
    ticker: str,
    mapping: dict[str, dict[str, dict[str, str]]],
    labels: Callable[[str], Sequence[str]],
) -> tuple[str, str] | str:
    """A legacy metric expression as ``("fact", metric)`` or ``("calc", formula)``, or why
    the kernel cannot compute it (legacy thesis_metric_series.MetricExpression)."""
    operation = str(expression.get("operation", "level"))
    parts = {
        key: cast(dict[str, Any], part)
        for key in ("input", "numerator", "denominator", "left", "right")
        if isinstance(part := expression.get(key), dict)
    }
    if operation == "level":
        name = str(expression.get("name") or "")
        mapped = _mapped(name, ticker, mapping, labels)
        if "cannot" in mapped:
            return mapped["cannot"]
        required_obj: object = expression.get("required_dimensions")
        if isinstance(required_obj, dict) and required_obj:
            required = population(cast(dict[str, Any], required_obj))
            if mapped.get("population") != required:  # legacy: the population must be stated
                return f"required_source_population_unavailable: {name} ({required})"
        if "fact" in mapped:
            return "fact", mapped["fact"]
        if "calc" in mapped:
            return "calc", mapped["calc"]
        return f"no kernel metric for {name}"
    if operation in _EXPRESSIONS:
        return "calc", _EXPRESSIONS[operation]
    if operation in ("ttm_ratio", "difference"):
        sides = ("numerator", "denominator") if operation == "ttm_ratio" else ("left", "right")
        if any(side not in parts for side in sides):
            return f"{operation} needs {' and '.join(sides)}"
        operands = [_compile(parts[side], ticker, mapping, labels) for side in sides]
        for got in operands:
            if isinstance(got, str):
                return got
            if got[0] != "fact":
                return f"{operation} needs two reported metrics, not {got[1]}"
        keys = [got[1] for got in operands if not isinstance(got, str)]
        if operation == "difference":
            return "calc", f"difference@1:{keys[0]},{keys[1]}"
        mixed = "_mixed" if expression.get("allow_mixed_basis") is True else ""
        return "calc", f"ttm_ratio{mixed}@1:{keys[0]}/{keys[1]}"
    if operation in ("yoy_pp", "delta", "yoy_decel_bps", "trend") and "input" in parts:
        inner = _compile(parts["input"], ticker, mapping, labels)
        if isinstance(inner, str):
            return inner
        if operation == "trend":
            side = "high" if expression.get("high") else "low"
            prefix = f"trend_{side}@1:{expression.get('lookback')}:{expression.get('horizon')}"
        else:
            prefix = f"{operation}@1"
        return "calc", f"{prefix}:{inner[1]}"
    return f"owner metric_expression {operation} has no kernel formula yet"


def _half_digit(row: Any) -> float:
    """Half of the last digit the source showed, in the fact's unit (0 when unknown)."""
    if row is None:
        return 0.0
    digits = re.search(r"\d[\d,]*(?:\.(\d+))?", str(row["raw_value_text"] or ""))
    if digits is None:
        return 0.0
    scale = float(row["scale"]) if row["scale"] not in (None, "") else 1.0
    return 0.5 * 10 ** (-len(digits.group(1) or "")) * scale


def _quarter_keys(store: KernelStore, ticker: str, metrics: Sequence[str]) -> set[tuple[str, str]]:
    keys: set[tuple[str, str]] = set()
    for metric in metrics:
        for end, kind in calc.series(store, ticker, metric):
            if kind and kind.startswith("Q"):
                keys.add((end, kind))
    return keys


def _previous(keys: set[tuple[str, str]], end: str) -> tuple[str, str] | None:
    day = dt.date.fromisoformat(end[:10])
    for key in sorted(keys, reverse=True):
        if 80 <= (day - dt.date.fromisoformat(key[0][:10])).days <= 100:
            return key
    return None


def _reader(
    store: KernelStore, ticker: str, spec: dict[str, str]
) -> tuple[set[tuple[str, str]], Callable[[str, str], Reading | str], str, str | None]:
    """Quarters on offer, a reader for one quarter, the source name and the value unit."""
    if "fact" in spec:
        metric = spec["fact"]
        values = calc.series(store, ticker, metric)
        rows = {
            int(row["id"]): row for row in store.facts_by_id([f.fact_id for f in values.values()])
        }

        def read_fact(end: str, kind: str) -> Reading | str:
            fact = values.get((end, kind))
            if fact is None or fact.value is None:
                return "no_fact"
            return fact.value, fact.fact_id, _half_digit(rows.get(fact.fact_id))

        unit = next((f.unit for f in values.values()), None)
        return _quarter_keys(store, ticker, [metric]), read_fact, f"fact:{metric}", unit
    formula_id = spec["calc"]
    formula = calc.formula(formula_id)
    if formula is None:
        return set(), lambda end, kind: "unknown_formula", f"calc:{formula_id}", None

    def read_calc(end: str, kind: str) -> Reading | str:
        got = calc.derive(store, ticker, formula_id, end, kind)
        if isinstance(got, calc.Failure):
            return got.reason
        fact_id, derivation = got
        return derivation.value, fact_id, 0.0

    unit = formula.unit
    if unit == calc.SAME:  # a level, change or trend keeps its input's unit
        unit = next((f.unit for f in calc.series(store, ticker, formula.inputs[0]).values()), None)
    return _quarter_keys(store, ticker, formula.inputs), read_calc, f"calc:{formula_id}", unit


def judge(
    store: KernelStore,
    ticker: str,
    rule: Rule,
    period_end: str,
    spec: dict[str, str],
) -> Verdict:
    """Judge one rule on single fiscal quarters, the latest at ``period_end``.

    Same semantics as the legacy evaluator: ``broken`` (legacy BREACH) needs all of the
    rule's adjacent quarters to breach; ``met`` with reason ``k_of_n_quarters_breach`` is
    legacy WARN; ``met`` with ``holds`` is OK. A missing quarter that would decide, a
    rounded figure on the threshold, or a rule no reported figure fits is
    ``cannot_judge`` (legacy UNRESOLVED). Quarters are always adjacent (80-100 days), so
    ``require_adjacent_quarters`` holds by construction.
    """
    note = spec.get("note")
    if rule.unported or rule.malformed or "cannot" in spec or not spec:
        reason = (
            f"not_ported: {rule.unported}"
            if rule.unported
            else f"malformed: {rule.malformed}"
            if rule.malformed
            else f"not_reported: {spec.get('cannot', 'no mapping from this rule to a fact or formula')}"
        )
        return Verdict(
            rule.rule_id, "cannot_judge", reason, period_end, None, None, None, "none", note
        )
    keys, read, source, unit = _reader(store, ticker, spec)
    compare = _COMPARE.get(rule.comparator)
    target = next((key for key in sorted(keys) if key[0][:10] == period_end[:10]), None)

    def verdict(status: str, reason: str, seen: list[tuple[str, str, float, int]]) -> Verdict:
        return Verdict(
            rule.rule_id,
            status,
            reason,
            period_end,
            target[1] if target else None,
            seen[0][2] if seen else None,
            unit,
            source,
            note,
            tuple(seen),
        )

    if compare is None:
        return verdict("cannot_judge", f"unknown_comparator: {rule.comparator}", [])
    factor = convert(1.0, unit, rule.unit) if unit is not None else 1.0
    if factor is None:
        return verdict("cannot_judge", f"unit_mismatch: rule {rule.unit}, value {unit}", [])
    unit = rule.unit  # every value below is converted to the rule's unit
    seen: list[tuple[str, str, float, int]] = []
    breaches = 0
    cursor = target
    periods = rule.consecutive_periods
    for index in range(periods):
        got = read(*cursor) if cursor is not None else "quarter_missing"
        if isinstance(got, str):
            if index == 0:
                return verdict(
                    "cannot_judge", "no_value_for_quarter" if cursor is None else got, seen
                )
            if breaches == index:  # every quarter so far breaches: the missing one decides
                return verdict("cannot_judge", f"quarter_{index + 1}_of_{periods}: {got}", seen)
            break
        raw_value, fact_id, raw_half = got
        assert cursor is not None
        value, half = raw_value * factor, raw_half * factor
        seen.append((cursor[0], cursor[1], value, fact_id))
        if half and abs(value - rule.threshold) <= half:
            return verdict("cannot_judge", "rounded_value_straddles_threshold", seen)
        if not compare(value, rule.threshold) and rule.soft:
            return verdict("met", "holds", seen)  # a soft rule fires only if every quarter breaches
        breaches += 1 if compare(value, rule.threshold) else 0
        cursor = _previous(keys, cursor[0])
    if breaches == periods:  # a soft rule only signals: legacy YELLOW, never a break
        return verdict(
            "watch" if rule.soft else "broken", f"{periods}_consecutive_quarters_breach", seen
        )
    if breaches == 0 or rule.soft:  # legacy soft GREEN unless every quarter breaches
        return verdict(
            "met", "holds" if breaches == 0 else f"{breaches}_of_{len(seen)}_quarters_breach", seen
        )
    return verdict("watch", f"{breaches}_of_{len(seen)}_quarters_breach", seen)  # legacy WARN


def judge_compound(
    store: KernelStore,
    ticker: str,
    rule: Rule,
    period_end: str,
    specs: Sequence[dict[str, str]],
) -> Verdict:
    """A compound soft rule, as legacy ``_eval_compound``: three-valued AND / OR over its
    children, so a child the data cannot judge leaves the rule ``cannot_judge`` unless
    another child decides it. Children are judged at the same quarter, so legacy
    ``require_same_period`` holds by construction."""
    if rule.unported or rule.malformed or not rule.children:
        return judge(store, ticker, rule, period_end, {})
    children = [
        judge(store, ticker, child, period_end, found)
        for child, found in zip(rule.children, specs, strict=True)
    ]
    fired = [{"watch": True, "met": False}.get(child.status) for child in children]
    decisive = rule.op == "or"  # OR: one fired child decides; AND: one clear child decides
    if decisive in fired:
        status = "watch" if decisive else "met"
    elif None in fired:
        status = "cannot_judge"
    else:
        status = "met" if decisive else "watch"
    reason = f"{rule.op}: " + "; ".join(
        f"{child.rule_id} {child.status} ({child.reason})" for child in children
    )
    quarters = tuple(quarter for child in children for quarter in child.quarters)
    target = next((child.period_type for child in children if child.period_type), None)
    return Verdict(
        rule.rule_id, status, reason, period_end, target, None, None, "compound", None, quarters
    )


def check(
    store: KernelStore,
    ticker: str,
    period_end: str,
    owner: Thesis | None = None,
    *,
    write: bool = True,
) -> list[Verdict]:
    """``thesis.check``: a code verdict for every rule, stored in ``thesis_checks``."""
    owner = owner or get(ticker)
    issuer_id = store.issuer_id(ticker)
    if owner is None or issuer_id is None:
        return []
    mapping = rule_map()
    verdicts: list[Verdict] = []

    def labels(name: str) -> list[str]:
        return store.metric_keys(issuer_id, name)

    for rule in owner.rules.values():
        if rule.children:
            specs = [spec(child, ticker, mapping, labels) for child in rule.children]
            verdicts.append(judge_compound(store, ticker, rule, period_end, specs))
            continue
        found = spec(rule, ticker, mapping, labels)
        reported = judge(store, ticker, rule, period_end, found)
        verdicts.append(reported)
        excluded = _excluding_items(store, ticker, rule, period_end, found, reported)
        if excluded is not None:
            verdicts.append(excluded)
    verdicts += rollup(owner.rules, verdicts, period_end)
    if write:
        record(store, issuer_id, verdicts, owner.sha256)
    return verdicts


def rollup(rules: dict[str, Rule], verdicts: Sequence[Verdict], period_end: str) -> list[Verdict]:
    """The holding's case per basis, as legacy ``_rollup_with_soft``: a broken break rule
    breaks it; a rule on watch, or a soft rule the data cannot judge, presses it; otherwise
    it is intact. A soft rule the kernel has not ported is named, not counted."""
    reported = {v.rule_id: v for v in verdicts if v.rule_id in rules}
    excluded = {
        v.rule_id.removesuffix(EX_ITEMS_BASIS): v
        for v in verdicts
        if v.rule_id.endswith(EX_ITEMS_BASIS)
    }
    bases = [("", reported)] + ([(EX_ITEMS_BASIS, {**reported, **excluded})] if excluded else [])
    out: list[Verdict] = []
    for suffix, chosen in bases:
        broken = [rid for rid, v in chosen.items() if v.status == "broken"]
        unported = [rid for rid, v in chosen.items() if v.reason.startswith("not_ported")]
        pressing = [
            rid
            for rid, v in chosen.items()
            if v.status == "watch"
            or (rules[rid].soft and v.status == "cannot_judge" and rid not in unported)
        ]
        status = "broken" if broken else "pressured" if pressing else "intact"
        named = broken or pressing
        reason = f"{status}: {', '.join(named)}" if named else "intact: nothing broken or on watch"
        soft_unported = [rid for rid in unported if rules[rid].soft]
        if soft_unported:
            reason += f"; {UNPORTED_NOTE}: {', '.join(soft_unported)}"
        out.append(Verdict(CASE + suffix, status, reason, period_end, None, None, None, "rollup"))
    return out


def _excluding_items(
    store: KernelStore,
    ticker: str,
    rule: Rule,
    period_end: str,
    found: dict[str, str],
    reported: Verdict,
) -> Verdict | None:
    """The rule judged excluding disclosed one-time items, when a judged quarter has any."""
    formula = calc.formula(found["calc"]) if "calc" in found else None
    if formula is None or found["calc"].startswith(calc.EX_ITEMS_FORMULA):
        return None
    keys = [facts.EX_ITEMS + m for m in formula.inputs if m.startswith("fin:")]
    ends = {end[:10] for end, *_ in reported.quarters} | {period_end[:10]}
    disclosed = keys and any(
        fact.period_end[:10] in ends for fact in facts.get(store, ticker, keys).facts
    )
    if not disclosed:
        return None
    excluded = judge(
        store,
        ticker,
        rule,
        period_end,
        {
            "calc": calc.EX_ITEMS_FORMULA + found["calc"],
            "note": "excluding the one-time items the release discloses",
        },
    )
    if [round(q[2], 6) for q in excluded.quarters] == [round(q[2], 6) for q in reported.quarters]:
        return None  # the stated figure excluding items equals the reported one
    return replace(excluded, rule_id=rule.rule_id + EX_ITEMS_BASIS)


def record(
    store: KernelStore, issuer_id: int, verdicts: Sequence[Verdict], thesis_sha256: str
) -> int:
    """Append the verdicts that differ from the latest stored ones; return how many."""
    own = not store.in_transaction
    if own:
        store.begin()
    written = 0
    for item in verdicts:
        citations = json.dumps(
            {
                "fact_ids": item.fact_ids,
                "quarters": [list(quarter) for quarter in item.quarters],
                "source": item.source,
                "note": item.note,
            },
            sort_keys=True,
        )
        latest = store.latest_thesis_check(issuer_id, item.rule_id, item.period_end)
        if latest is not None and (
            latest["status"],
            latest["reason"],
            latest["citations_json"],
            latest["thesis_sha256"],
        ) == (item.status, item.reason, citations, thesis_sha256):
            continue
        store.insert_one(
            "thesis_checks",
            {
                "issuer_id": issuer_id,
                "checked_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
                "line_key": item.rule_id,
                "status": item.status,
                "reason": item.reason,
                "citations_json": citations,
                "artifact_id": None,
                "period_end": item.period_end,
                "period_type": item.period_type,
                "value": item.value,
                "thesis_sha256": thesis_sha256,
            },
        )
        written += 1
    if own:
        store.commit()
    return written
