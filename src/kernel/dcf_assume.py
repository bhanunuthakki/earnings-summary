"""``dcf_assume``: the LLM assumption pass for an FCFF run (legacy ``refresh_dcf_assumptions``).

One membership call through ``kernel.llm`` proposes the owner-set drivers (segment growth,
margins, tax, capex, terminal method, basis, multiple, g) from the run's reported facts and
stored consensus. The result is a preview: numbers in range become ``--set`` edits the owner
reviews and saves with ``kernel dcf edit``; nothing is stored but the ``llm_call`` row. Only
numbers and each field's anchor class come back; the model's prose is not shown, because
an assumption proposal is analyst inference and the pass does not check prose against facts.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, cast

from kernel import dcf, facts, llm
from kernel.store import KernelStore

PURPOSE = "dcf_assumptions"
HISTORY = tuple(
    f"fin:{k}"
    for k in (
        "revenue",
        "operating_income",
        "depreciation_and_amortization",
        "capital_expenditure",
        "stock_based_compensation",
    )
)
BOUNDS = {  # a proposal outside these is refused, never clipped
    "near": (-0.5, 1.0),
    "term": (-0.05, 0.08),
    "near_op_margin": (-0.5, 0.8),
    "terminal_op_margin": (-0.5, 0.8),
    "tax_rate": (0.0, 0.5),
    "capex_pct_revenue": (0.0, 0.6),
    "terminal_capex_da": (0.3, 3.0),
    "exit_multiple": (0.5, 75.0),
    "terminal_growth_g": (-0.02, 0.06),
}
METHODS, BASES = ("Exit multiple", "Perpetuity"), ("EV/EBITDA", "EV/Sales", "EV/EBIT", "EV/FCF")


def context(store: KernelStore, ticker: str, inputs: dict[str, Any]) -> str:
    """Reported annual history with fact cites, stored consensus revenue, the current inputs."""
    found = facts.get(store, ticker, list(HISTORY)).facts
    lines = [
        f"{f.metric_key} FY{f.period_end}: {f.value:,.0f} {f.unit or ''} {f.cite}"
        for f in sorted(found, key=lambda f: (f.metric_key, f.period_end))
        if f.dims == "{}" and f.period_type == "FY" and f.value is not None
    ][-30:]
    for k in store.series_keys(ticker, "consensus"):
        if ":revenue:" in k and (got := store.series(k, latest_only=True)) and got[0]["value"]:
            lines.append(f"consensus revenue {k.rsplit(':', 1)[1]}: {got[0]['value']:,.0f} "
                         f"{got[0]['currency'] or ''} [s:{got[0]['id']}]")  # fmt: skip
    shown = {k: v for k, v in inputs.items() if not k.startswith(("bull:", "bear:", "weight:"))}
    return "\n".join([*lines, "Current model inputs:", json.dumps(shown, sort_keys=True)])


def prompt(ticker: str, text: str, names: list[str]) -> str:
    segs = ", ".join(f'"{s}": {{"near_term_growth": 0.10, "terminal_growth": 0.03}}' for s in names)
    return f"""You are a valuation analyst setting a 10-year FCFF DCF for {ticker} in the style \
of Aswath Damodaran. Ground every driver in the reported data below. Fade growth toward a mature \
terminal rate; let margins normalize through operating leverage; converge capex toward \
maintenance (capex/D&A near 1.0x) by the terminal year. Margins exclude stock compensation \
(the model subtracts it). Form your own view first, then compare with consensus; do not move \
a value only to close a gap. Facts carry [f:ID] cites; consensus rows carry [s:ID].

{text}

Return ONLY a JSON object with exactly these keys:
{{"segments": {{{segs}}}, "near_term_op_margin": 0.20, "terminal_op_margin": 0.25,
"tax_rate": 0.21, "capex_pct_revenue": 0.05, "terminal_capex_da": 1.05,
"terminal_method": "Exit multiple", "exit_basis": "EV/EBITDA", "exit_multiple": 15.0,
"terminal_growth_g": 0.03,
"anchors": {{"<field>": "reported_fact | calculation | management_statement | external_estimate | judgment"}}}}
terminal_method is "Exit multiple" or "Perpetuity"; exit_basis is one of {", ".join(BASES)}."""


def _parse(text: str) -> dict[str, Any]:
    body = text.strip().removeprefix("```json").removeprefix("```").removesuffix("```")
    start, end = body.find("{"), body.rfind("}")
    try:
        raw: object = json.loads(body[start : end + 1])
    except ValueError as error:
        raise dcf.DcfError("the assumption pass returned no JSON object") from error
    if not isinstance(raw, dict):
        raise dcf.DcfError("the assumption pass returned no JSON object")
    return cast(dict[str, Any], raw)


def _num(value: object, bound: tuple[float, float]) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    return float(value) if bound[0] <= float(value) <= bound[1] else None


def propose(
    store: KernelStore,
    ticker: str,
    *,
    on: str,
    complete: Callable[[str], llm.Completion] = llm.complete,
) -> dict[str, Any]:
    """One call: the proposed ``--set`` edits, the refused fields and a valued preview."""
    base = dcf.latest(store, ticker)
    if base is None:
        raise dcf.DcfError(f"no DCF stored for {ticker}; start one with kernel dcf new")
    detail = json.loads(base["detail_json"])
    if detail["engine"] != "fcff":
        raise dcf.DcfError(f"{ticker}: the assumption pass covers FCFF runs only")
    inputs = cast(dict[str, Any], detail["inputs"])
    names = dcf.segments(inputs)
    asked = prompt(ticker, context(store, ticker, inputs), names)
    try:
        outcome: llm.Completion | llm.LLMError = complete(asked)
    except llm.LLMError as error:
        outcome = error
    llm.record(store, outcome, ticker=ticker, purpose=PURPOSE, prompt=asked)
    if isinstance(outcome, llm.LLMError):
        raise dcf.DcfError(f"assumption pass failed: {outcome.reason}")
    got = _parse(outcome.text)
    wanted: dict[str, tuple[object, tuple[float, float]]] = {}
    segs = cast(dict[str, dict[str, object]], got.get("segments") or {})
    for s in names:
        for field, part in (("near_term_growth", "near"), ("terminal_growth", "term")):
            wanted[f"seg:{s}:{part}"] = ((segs.get(s) or {}).get(field), BOUNDS[part])
    wanted["near_op_margin"] = (got.get("near_term_op_margin"), BOUNDS["near_op_margin"])
    for key in ("terminal_op_margin", "tax_rate", "terminal_capex_da", "exit_multiple"):
        wanted[key] = (got.get(key), BOUNDS[key])
    wanted["terminal_growth_g"] = (got.get("terminal_growth_g"), BOUNDS["terminal_growth_g"])
    changes: dict[str, str] = {}
    refused: dict[str, object] = {}
    for key, (value, bound) in wanted.items():
        number = _num(value, bound)
        if number is None:
            refused[key] = value
        else:
            changes[key] = repr(number)
    year1 = float(detail["outputs"]["rows"][0]["revenue"])
    capex = _num(got.get("capex_pct_revenue"), BOUNDS["capex_pct_revenue"])
    if capex is None:
        refused["capex_pct_revenue"] = got.get("capex_pct_revenue")
    else:
        changes["capex_y1_m"] = repr(capex * year1)
    for key, field, allowed in (
        ("terminal_method", "terminal_method", METHODS),
        ("terminal_basis", "exit_basis", BASES),
    ):
        if got.get(field) in allowed:
            changes[key] = str(got[field])
        else:
            refused[key] = got.get(field)
    changes = {k: v for k, v in changes.items() if str(inputs.get(k)) != v}
    try:
        preview = cast(dict[str, Any], dcf.edit(store, ticker, changes, on=on, preview=True))
        valued: dict[str, Any] = {k: v["value_per_share"] for k, v in preview["scenarios"].items()
                                  if isinstance(v, dict)}  # fmt: skip
    except dcf.DcfError as error:
        valued = {"error": str(error)}
    anchors = got.get("anchors")
    return {
        "from_run": f"[s:{base['id']}]",
        "changes": changes,
        "refused": refused,
        "anchors": anchors if isinstance(anchors, dict) else {},
        "preview": valued,
        "label": "analyst inference: a model proposal for the owner to review, not saved",
        "model": outcome.model,
    }
