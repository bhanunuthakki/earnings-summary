"""``dcf_check``: deterministic run-native DCF gate (M1-M4, E1-E2, W1/W4-W8, C1-C4, and 33
Damodaran corporate-finance checks across 6 pillars: T1-T6, R1-R6, D1-D6, K1-K6, N1-N5, X1-X4).

``check_run`` checks a stored DCF run directly against the store — no ``.xlsx`` workbook is
required. Severity has 3 tiers:
- **block**: mathematical impossibility, accounting/currency/funding violation, or history rewrite.
- **escalate**: severe corporate-finance law breach or extreme economic implausibility.
- **flag**: soft diagnostic warning surfaced visibly without blocking.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import math
import re
import sqlite3
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any, TypeGuard, cast

from kernel import dcf, dcf_drivers, dcf_exit, dcf_history, dcf_terminal, facts, issuers, market
from kernel.store import KernelStore

CLOSE = 1e-6
_CASES = ("bear", "base", "bull")
# Structural integrity checks enforced at write time in ``dcf.save(..., enforce_gate=True)``.
# Corporate-finance Damodaran checks (T1-T6, R1-R6, D1-D6, K1-K6, N1-N5, X1-X4) are returned in
# full by ``check_run`` and enforced by the prerequisite gate (``dcf_judge``, ``dcf check``,
# ``dcf_assume`` Pass 2, and ``dcf_workspace``) without preventing mid-edit or audit saves.
SAVE_GATE_IDS: frozenset[str] = frozenset({"M1", "M2", "M3", "M4", "E1", "E2", "S1"})


def is_number(value: Any) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _apart(a: float, b: float) -> bool:
    return abs(a - b) > CLOSE * max(1.0, abs(a), abs(b))


@dataclass(frozen=True)
class Finding:
    id: str
    severity: str  # block, escalate, or flag
    cells: tuple[str, ...]
    words: str

    def __str__(self) -> str:
        where = ", ".join(self.cells[:4]) + (
            f" and {n} more" if (n := len(self.cells) - 4) > 0 else ""
        )
        return f"{self.severity} {self.id}: {self.words}" + (f" ({where})" if where else "")


@dataclass(frozen=True)
class Report:
    findings: tuple[Finding, ...]

    @property
    def blocks(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "block"]

    @property
    def escalations(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "escalate"]

    @property
    def flags(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "flag"]

    @property
    def ok(self) -> bool:
        return not self.blocks

    @property
    def clear(self) -> bool:
        return not self.blocks and not self.escalations


# --- run-native gate (M1-M4 math, E1-E2 evidence, W1/W4/C1-C3 warnings) ----------------------

_FACT_CITE = re.compile(r"^\[f:(\d+)\]$")
_PASSAGE_CITE = re.compile(r"^\[p:(\d+)\]$")
_STRATEGIC = re.compile(r"\b(?:strategic[\s_-]+investments?|equity[\s_-]+stakes?)\b", re.I)
_CURRENCY_SYMBOLS = {
    "$": "USD",
    "US$": "USD",
    "NT$": "TWD",
    "€": "EUR",
    "£": "GBP",
    "R$": "BRL",
    "C$": "CAD",
    "A$": "AUD",
    "HK$": "HKD",
    "¥": "JPY",
    "NTD": "TWD",
    "RMB": "CNY",
}
_MONEY_M = re.compile(
    r"(?<![\w:$€£¥])(?:([A-Z]{0,3}[$€£¥]|(?-i:[A-Z]{3}))\s*)?"
    r"(\d[\d,]*(?:\.\d+)?)(?:\s*(billions?|bn|b|millions?|mn|m))?"
    r"\b(?![%\d]|[.,]\d)(?:\s+(?-i:([A-Z]{3}))\b)?",
    re.I,
)


def _scenario_value(scenarios: Mapping[str, Any], case: str) -> float | None:
    entry = scenarios.get(case)
    if isinstance(entry, Mapping):
        val = cast(Mapping[str, Any], entry).get("value_per_share")
        return float(val) if is_number(val) else None
    return float(entry) if is_number(entry) else None


def _note_text(
    value: Any, named: bool = False, *, target_key: str = "strategic_investments_m"
) -> Iterator[tuple[str, bool]]:
    if isinstance(value, str):
        for sentence in re.split(r"[;\n]|\.\s+", value):
            yield sentence, named
    elif isinstance(value, Mapping):
        for key, child in cast(Mapping[str, Any], value).items():
            yield from _note_text(child, named or key == target_key, target_key=target_key)
    elif isinstance(value, list):
        for child in cast(list[Any], value):
            yield from _note_text(child, named, target_key=target_key)


def _discloses_strategic(source: Mapping[str, Any], strategic: float, currency: str) -> bool:
    assumption = cast(Mapping[str, Any], source.get("assumption_pass") or {})
    notes = (
        source.get("reasons"),
        source.get("note"),
        *(assumption.get(k) for k in ("prose", "reasoning", "narrative", "why", "records")),
    )
    for text, named in _note_text(list(notes)):
        if not (named or _STRATEGIC.search(text)):
            continue
        for prefix, number, unit, suffix in _MONEY_M.findall(text):
            if not (prefix or suffix or unit or named):
                continue
            if any(
                _CURRENCY_SYMBOLS.get(mark.upper(), mark.upper()) != currency
                for mark in (prefix, suffix)
                if mark
            ):
                continue
            if unit:
                scale = 1_000.0 if unit.lower().startswith("b") else 1.0
            else:
                scale = 1.0 if named and not (prefix or suffix) else 1e-6
            precision = len(number.partition(".")[2])
            tolerance = min(scale / 2 / 10**precision, 0.05 * strategic)
            if abs(float(number.replace(",", "")) * scale - strategic) <= tolerance:
                return True
    return False


def _check_bridge(
    engine: str,
    inputs: Mapping[str, Any],
    outputs: Mapping[str, Any],
    scenarios: Mapping[str, Any],
    source: Mapping[str, Any],
    stored_value: float,
    reporting_currency: str,
) -> list[Finding]:
    """M1: value bridge adds up, case order holds, and owner overrides are preserved."""
    findings: list[Finding] = []
    vps = outputs.get("value_per_share")
    if is_number(vps) and _apart(float(vps), stored_value):
        findings.append(
            Finding(
                "M1",
                "block",
                ("run:outputs:value_per_share",),
                f"Stored value {stored_value:.2f} disagrees with outputs.value_per_share {float(vps):.2f}",
            )
        )
    pv_flows = outputs.get("pv_flows_m")
    pv_term = outputs.get("pv_terminal_m")
    op_val = outputs.get("operating_value_m")
    eq_val = outputs.get("equity_value_m")
    if (
        is_number(pv_flows)
        and is_number(pv_term)
        and is_number(op_val)
        and _apart(float(pv_flows) + float(pv_term), float(op_val))
    ):
        findings.append(
            Finding(
                "M1",
                "block",
                ("run:outputs:operating_value_m",),
                "PV of flows plus PV of terminal value does not equal operating value",
            )
        )
    strategic = float(inputs.get("strategic_investments_m") or 0.0) if engine != "fcff" else 0.0
    if is_number(op_val) and is_number(eq_val) and is_number(inputs.get("cash_m")):
        cash = float(inputs["cash_m"])
        debt = float(inputs.get("total_debt_m") or 0.0)
        if _apart(float(op_val) + cash + strategic - debt, float(eq_val)):
            findings.append(
                Finding(
                    "M1",
                    "block",
                    ("run:outputs:equity_value_m",),
                    "Operating value plus net cash does not equal equity value",
                )
            )
    if is_number(eq_val) and is_number(vps) and is_number(inputs.get("diluted_shares_m")):
        shares_m = float(inputs["diluted_shares_m"])
        traded = float(inputs.get("adr_ratio") or 1.0) * float(inputs.get("fx_to_usd") or 1.0)
        if shares_m <= 0 or traded <= 0:
            findings.append(
                Finding(
                    "M1",
                    "block",
                    ("run:outputs:value_per_share",),
                    "Diluted shares and traded conversion must be positive",
                )
            )
        else:
            expected = float(eq_val) / shares_m * traded
            if _apart(expected, float(vps)):
                findings.append(
                    Finding(
                        "M1",
                        "block",
                        ("run:outputs:value_per_share",),
                        "Equity value divided by diluted shares does not equal value per share",
                    )
                )
            if (
                eq_val > 0
                and strategic / eq_val > 0.02
                and not _discloses_strategic(source, strategic, reporting_currency)
            ):
                impact = strategic / shares_m * traded
                currency = source.get("quote_currency") or "USD"
                findings.append(
                    Finding(
                        "W8",
                        "flag",
                        ("run:inputs:strategic_investments_m", "run:outputs:equity_value_m"),
                        f"Strategic investments add {strategic:,.6f}".rstrip("0").rstrip(".")
                        + f"m {reporting_currency} ({strategic / eq_val:.2%} of base equity; "
                        f"{currency} {impact:,.2f} per share), but no assumption note discloses the amount",
                    )
                )
    if engine in dcf_drivers.ENGINES:
        vals = [_scenario_value(scenarios, c) for c in _CASES]
        if all(v is not None for v in vals):
            bear, base, bull = (cast(float, v) for v in vals)
            if not (bear <= base <= bull):
                findings.append(
                    Finding(
                        "M1",
                        "block",
                        ("run:scenarios",),
                        f"Cases do not rise in order: bear {bear:.2f}, base {base:.2f}, bull {bull:.2f}",
                    )
                )
    last_override: dict[str, Any] = {}
    for entry in cast(list[dict[str, Any]], source.get("overrides") or []):
        last_override[str(entry["key"])] = entry["to"]
    for key, val in last_override.items():
        if inputs.get(key) != val:
            findings.append(
                Finding(
                    "M1",
                    "block",
                    (f"run:inputs:{key}",),
                    f"Owner override {key}={val} was lost (run has {inputs.get(key)})",
                )
            )
    return findings


def _exit_entry(outputs: Mapping[str, Any], case: str, horizon: str) -> Mapping[str, Any]:
    cases = cast(Mapping[str, Any], outputs.get("exit") or {})
    return cast(Mapping[str, Any], (cases.get(case) or {}).get(horizon) or {})


def _year5_exit_value(
    engine: str, inputs: Mapping[str, Any], outputs: Mapping[str, Any], exit5: Mapping[str, Any]
) -> float | None:
    ev, horizon, wacc = exit5.get("exit_ev_m"), exit5.get("holding_years"), outputs.get("wacc")
    shares = inputs.get("diluted_shares_m")
    rows = cast(list[dict[str, Any]], outputs.get("rows") or [])
    if not (
        len(rows) >= 5
        and is_number(ev)
        and is_number(horizon)
        and is_number(wacc)
        and wacc > -1
        and is_number(shares)
        and shares > 0
    ):
        return None
    if engine in dcf_drivers.ENGINES:
        flows = [r.get("owner_ufcf") for r in rows[:5]]
        times = dcf_drivers._discount_years(inputs)[:5]  # pyright: ignore[reportPrivateUsage]
        reported = dcf_drivers._reported(inputs)[0]  # pyright: ignore[reportPrivateUsage]
    elif engine == "fcff":
        flows = [r.get("fcf") for r in rows[:5]]
        times = [horizon - 4 + k for k in range(5)]
        reported = float(inputs.get("ytd:fcf_m") or 0.0)
    else:
        return None
    values = [float(flow) for flow in flows if is_number(flow)]
    if len(values) != 5:
        return None
    pv = sum(flow / (1 + wacc) ** t for t, flow in zip(times, values, strict=True))
    pv -= reported / (1 + wacc) ** times[0]
    equity, operating = outputs.get("equity_value_m"), outputs.get("operating_value_m")
    if not (is_number(equity) and is_number(operating)):
        return None
    traded = float(inputs.get("adr_ratio") or 1.0) * float(inputs.get("fx_to_usd") or 1.0)
    return (pv + ev / (1 + wacc) ** horizon + equity - operating) / shares * traded


def _check_terminal_math(
    engine: str, inputs: Mapping[str, Any], outputs: Mapping[str, Any]
) -> list[Finding]:
    if engine not in dcf_drivers.ENGINES and engine != "fcff":
        return []
    findings: list[Finding] = []
    implied = cast(Mapping[str, Any], outputs.get("implied_g") or {})
    for horizon in ("5", "10"):
        bear = _exit_entry(outputs, "bear", horizon)
        base = _exit_entry(outputs, "base", horizon)
        bg = bear.get("implied_g", implied.get("bear") if horizon == "10" else None)
        g = base.get("implied_g", implied.get("base") if horizon == "10" else None)
        addr = f"run:exit:bear:{horizon}"
        if is_number(bg) and is_number(g) and bg > g + dcf_terminal.BEAR_IMPLIED_G_TOLERANCE:
            findings.append(
                Finding(
                    "W5",
                    "flag",
                    (addr, f"run:exit:base:{horizon}"),
                    f"Year-{horizon} bear implied perpetual growth {bg:.2%} exceeds base {g:.2%}",
                )
            )
        if horizon != "10" or not is_number(bg):
            continue
        growth = bear.get("revenue_growth")
        if not is_number(growth) and engine in dcf_drivers.ENGINES:
            with contextlib.suppress(KeyError, ValueError, ZeroDivisionError):
                kind = dcf_drivers.ARCHETYPES[engine.removeprefix(dcf_drivers.PREFIX)]
                f = dcf_drivers._check(inputs, kind)  # pyright: ignore[reportPrivateUsage]
                rows = dcf_drivers._statement(f, kind, "bear")  # pyright: ignore[reportPrivateUsage]
                growth = rows[-1]["revenue"] / rows[-2]["revenue"] - 1
        if is_number(growth) and bg - growth > 0.005 and not math.isclose(bg - growth, 0.005):
            findings.append(
                Finding(
                    "W6",
                    "flag",
                    (addr,),
                    f"Bear implied perpetual growth {bg:.2%} exceeds Year-10 revenue growth "
                    f"{growth:.2%} by {(bg - growth) * 100:.2f} pp",
                )
            )
    headline = outputs.get("value_per_share")
    exit5 = _exit_entry(outputs, "base", "5")
    made_y5_assumption = engine != "fcff" or (
        is_number(inputs.get("exit_multiple_y5")) and inputs.get("terminal_method") != "Perpetuity"
    )
    # Legacy entries without implied P/E may also have exit EV on the wrong earnings basis.
    if made_y5_assumption and is_number(headline) and headline != 0 and "implied_exit_pe" in exit5:
        value = _year5_exit_value(engine, inputs, outputs, exit5)
        if value is not None:
            gap = abs((value - headline) / headline)
            if gap > 0.12 and not math.isclose(gap, 0.12):
                findings.append(
                    Finding(
                        "W7",
                        "flag",
                        ("run:exit:base:5", "run:outputs:value_per_share"),
                        f"Year-5 exit implies {value:,.2f} per share today versus headline "
                        f"base DCF {headline:,.2f}, a {gap:.1%} difference",
                    )
                )
    return findings


def _check_wacc_and_exit(
    engine: str, inputs: Mapping[str, Any], outputs: Mapping[str, Any]
) -> list[Finding]:
    """M2: WACC/Ke match inputs, and any stored Exit IRR solves its own dated cash flows."""
    driver = engine in dcf_drivers.ENGINES
    findings = _check_terminal_math(engine, inputs, outputs)
    if driver and is_number(outputs.get("wacc")):
        want_wacc = float(dcf_drivers.driver_wacc(inputs))
        if _apart(want_wacc, float(outputs["wacc"])):
            findings.append(
                Finding(
                    "M2",
                    "block",
                    ("run:outputs:wacc",),
                    f"WACC {float(outputs['wacc']):.4%} does not match inputs ({want_wacc:.4%})",
                )
            )
    if driver and is_number(outputs.get("cost_of_equity")):
        want_ke = float(dcf_drivers.cost_of_equity(inputs))
        if _apart(want_ke, float(outputs["cost_of_equity"])):
            findings.append(
                Finding(
                    "M2",
                    "block",
                    ("run:outputs:cost_of_equity",),
                    f"Cost of equity {float(outputs['cost_of_equity']):.4%} disagrees with inputs",
                )
            )
    if not driver and engine not in ("fcff", "platform_fcfe"):
        return findings
    exit_data = outputs.get("exit")
    if isinstance(exit_data, dict):
        fcfe = engine == "platform_fcfe"
        want_purchase = dcf_exit.entry_purchase(
            inputs, "shares" if fcfe else "diluted_shares_m", traded=not fcfe
        )
        for case, horizons in cast(dict[str, Any], exit_data).items():
            if not isinstance(horizons, dict):
                continue
            for h_key, entry in cast(dict[str, Any], horizons).items():
                if not isinstance(entry, dict):
                    continue
                item = cast(dict[str, Any], entry)
                addr = (f"run:exit:{case}:{h_key}",)
                irr = item.get("irr")
                flows = cast(list[list[float]], item.get("flows") or [])
                if irr is None:
                    if not item.get("irr_reason"):
                        findings.append(
                            Finding(
                                "M2",
                                "block",
                                addr,
                                f"Exit {case} year {h_key} has null IRR with no irr_reason",
                            )
                        )
                elif is_number(irr):
                    if float(irr) <= -1.0:
                        findings.append(
                            Finding(
                                "M2",
                                "block",
                                addr,
                                f"Exit {case} year {h_key} IRR {float(irr):.4%} must exceed -100%",
                            )
                        )
                    elif not flows:
                        findings.append(
                            Finding(
                                "M2",
                                "block",
                                addr,
                                f"Exit {case} year {h_key} has an IRR without dated flows",
                            )
                        )
                    else:
                        first_t, first_a = float(flows[0][0]), float(flows[0][1])
                        if (
                            abs(first_t) > 1e-4
                            or want_purchase is None
                            or _apart(first_a, want_purchase)
                        ):
                            findings.append(
                                Finding(
                                    "M2",
                                    "block",
                                    addr,
                                    f"Exit {case} year {h_key} purchase flow disagrees with price times shares",
                                )
                            )
                        purchase = abs(first_a)
                        residual = sum(float(a) / (1.0 + float(irr)) ** float(t) for t, a in flows)
                        if purchase > 0 and abs(residual) > 1e-4 * purchase:
                            findings.append(
                                Finding(
                                    "M2",
                                    "block",
                                    addr,
                                    f"Exit {case} year {h_key} IRR does not solve its own dated flows",
                                )
                            )
    return findings


def _check_history(
    store: KernelStore,
    ticker: str,
    engine: str,
    detail: Mapping[str, Any],
) -> list[Finding]:
    """M3 (segments sum to revenue), M4 (EBIT tie-out), E1 (reported facts resolve), W1 (implied Q4)."""
    raw_hist = detail.get("history")
    if not isinstance(raw_hist, dict):
        return []
    hist = cast(dict[str, Any], raw_hist)
    columns = cast(list[str], hist.get("columns") or [])
    rows = cast(list[dict[str, Any]], hist.get("rows") or [])
    outputs = cast(dict[str, Any], detail.get("outputs") or {})
    spec = dcf_drivers.load_spec(ticker) if engine in dcf_drivers.ENGINES else None
    hist_map = dict(spec.historical_metrics) if spec is not None else {}
    findings: list[Finding] = []

    by_key: dict[str, dict[str, Any]] = {}
    cited_fact_ids: set[int] = set()
    for r in rows:
        rk = str(r.get("key") or "")
        by_key[rk] = r
        for cell in cast(dict[str, dict[str, Any]], r.get("cells") or {}).values():
            for cite in cast(list[str], cell.get("cites") or []):
                if m := _FACT_CITE.fullmatch(str(cite)):
                    cited_fact_ids.add(int(m[1]))

    issuer_id = store.issuer_id(ticker)
    known_facts = {int(f["id"]): f for f in store.facts_by_id(sorted(cited_fact_ids))}

    # E1: every reported history cell resolves to an admitted filing fact of the right issuer/metric
    for r in rows:
        rk = str(r.get("key") or "")
        row_metric = r.get("metric")
        for col, cell in cast(dict[str, dict[str, Any]], r.get("cells") or {}).items():
            if cell.get("tier") != "reported":
                continue
            addr = (f"run:history:{rk}:{col}",)
            cites = cast(list[str], cell.get("cites") or [])
            if not cites:
                findings.append(
                    Finding("E1", "block", addr, "Reported history cell has no fact cite")
                )
                continue
            for cite in cites:
                m = _FACT_CITE.fullmatch(str(cite))
                fact_row = known_facts.get(int(m[1])) if m is not None else None
                if fact_row is None:
                    findings.append(
                        Finding(
                            "E1",
                            "block",
                            addr,
                            f"Reported history cell cite {cite!r} does not resolve",
                        )
                    )
                elif (issuer_id is not None and int(fact_row["issuer_id"]) != issuer_id) or (
                    isinstance(row_metric, str) and str(fact_row["metric_key"]) != row_metric
                ):
                    findings.append(
                        Finding(
                            "E1",
                            "block",
                            addr,
                            f"Reported history cell cite {cite!r} disagrees with issuer or metric",
                        )
                    )

    # M3: segments sum to total revenue (only block when all declared spec segments are mapped;
    # overlay is optional in history since forecast-only overlays have no historical rows; emit a
    # visible flag if declared segments are partially unmapped so gaps are never silent)
    rev_row = by_key.get("revenue")
    declared_segs = [f"{s.key}_revenue" for s in spec.segments] if spec is not None else []
    missing_segs = [k for k in declared_segs if k not in by_key]
    if declared_segs:
        seg_keys = [
            *[k for k in declared_segs if k in by_key],
            *(["overlay_revenue"] if "overlay_revenue" in by_key else []),
        ]
    else:
        seg_keys = [
            k
            for k in (
                "seg_a_revenue",
                "seg_b_revenue",
                "seg_c_revenue",
                "seg_d_revenue",
                "overlay_revenue",
            )
            if k in by_key
        ]
    if rev_row is not None and missing_segs:
        findings.append(
            Finding(
                "M3",
                "flag",
                ("run:history:revenue",),
                f"Segment sum not checked: missing history for {', '.join(missing_segs)}",
            )
        )
    elif rev_row is not None and seg_keys:
        sev_m3 = "block" if any(k in hist_map for k in seg_keys) else "flag"
        rev_cells = cast(dict[str, dict[str, Any]], rev_row.get("cells") or {})
        for col in (*dcf_history.FY_COLS, "ltm"):
            rv = rev_cells.get(col, {}).get("value")
            parts = [
                cast(dict[str, dict[str, Any]], by_key[k].get("cells") or {})
                .get(col, {})
                .get("value")
                for k in seg_keys
            ]
            if is_number(rv) and all(is_number(p) for p in parts):
                tot = sum(float(p) for p in parts if is_number(p))
                tol = max(1.0, 0.001 * abs(float(rv)))
                if abs(tot - float(rv)) > tol:
                    findings.append(
                        Finding(
                            "M3",
                            sev_m3,
                            (f"run:history:revenue:{col}",),
                            f"Segments sum to {tot:,.1f}m vs total revenue {float(rv):,.1f}m",
                        )
                    )

    # M4: EBIT ties out (GP - OpEx [- opex_provision if declared] == EBIT)
    gp_row, ebit_row = by_key.get("gross_profit"), by_key.get("ebit")
    rd_row = by_key.get("research_and_development")
    sm_row, ga_row, sga_row = (
        by_key.get("sales_and_marketing"),
        by_key.get("general_and_administrative"),
        by_key.get("sga"),
    )
    prov_row = by_key.get("opex_provision") if "opex_provision" in hist_map else None
    if rev_row is not None and gp_row is not None and ebit_row is not None:
        sev_m4 = "block" if "opex_provision" in hist_map else "flag"
        for col in (*dcf_history.FY_COLS, "ltm"):
            rv = cast(dict[str, dict[str, Any]], rev_row["cells"]).get(col, {}).get("value")
            gp = cast(dict[str, dict[str, Any]], gp_row["cells"]).get(col, {})
            if gp.get("basis_verified") is False:
                continue
            # Older history did not mark the fallback, but retained its component fact cites.
            if gp.get("tier") == "derived" and any(
                (m := _FACT_CITE.fullmatch(cite)) is not None
                and (fact := known_facts.get(int(m[1]))) is not None
                and fact["metric_key"] == "fin:cost_of_revenue"
                for cite in cast(list[str], gp.get("cites") or [])
            ):
                continue
            gpv = gp.get("value")
            ebv = cast(dict[str, dict[str, Any]], ebit_row["cells"]).get(col, {}).get("value")
            rdv = (
                cast(dict[str, dict[str, Any]], rd_row["cells"]).get(col, {}).get("value")
                if rd_row
                else None
            )
            if not (is_number(rv) and is_number(gpv) and is_number(ebv) and is_number(rdv)):
                continue
            smv = (
                cast(dict[str, dict[str, Any]], sm_row["cells"]).get(col, {}).get("value")
                if sm_row
                else None
            )
            gav = (
                cast(dict[str, dict[str, Any]], ga_row["cells"]).get(col, {}).get("value")
                if ga_row
                else None
            )
            sgav = (
                cast(dict[str, dict[str, Any]], sga_row["cells"]).get(col, {}).get("value")
                if sga_row
                else None
            )
            if is_number(smv) and is_number(gav):
                opex = float(smv) + float(gav) + float(rdv)
            elif is_number(sgav):
                opex = float(sgav) + float(rdv)
            else:
                continue
            if prov_row is not None:
                pv = cast(dict[str, dict[str, Any]], prov_row["cells"]).get(col, {}).get("value")
                if not is_number(pv):
                    continue
                opex += float(pv)
            implied_ebit = float(gpv) - opex
            tol = max(1.0, 0.001 * abs(float(rv)))
            if abs(implied_ebit - float(ebv)) > tol:
                findings.append(
                    Finding(
                        "M4",
                        sev_m4,
                        (f"run:history:ebit:{col}",),
                        f"GP minus OpEx gives EBIT {implied_ebit:,.1f}m vs reported {float(ebv):,.1f}m",
                    )
                )

    # W1: implied Q4 shown when 3 YTD quarters and FY1E forecast exist, labeled inferred
    if rev_row is not None:
        rev_cells = cast(dict[str, dict[str, Any]], rev_row.get("cells") or {})
        ytd_c = rev_cells.get("ytd")
        has_3q = (
            ytd_c is not None
            and ytd_c.get("basis") == "YTD"
            and ytd_c.get("value") is not None
            and len(cast(list[str], ytd_c.get("cites") or [])) >= 3
        )
        has_fy1 = isinstance(outputs.get("rows"), list) and bool(outputs["rows"])
        if has_3q and has_fy1 and "implied_q4" not in columns:
            findings.append(
                Finding(
                    "W1",
                    "flag",
                    ("run:history:columns",),
                    "9M YTD and FY1E forecast exist but implied_q4 column is not shown",
                )
            )
        if "implied_q4" in columns:
            iq4 = rev_cells.get("implied_q4")
            if iq4 is not None and iq4.get("value") is not None and iq4.get("tier") != "inferred":
                findings.append(
                    Finding(
                        "W1",
                        "flag",
                        ("run:history:revenue:implied_q4",),
                        f"implied_q4 must be labeled inferred, got {iq4.get('tier')!r}",
                    )
                )
    return findings


def _norm_ws(text: str) -> str:
    return " ".join(text.split())


def _check_quotes(store: KernelStore, ticker: str, detail: Mapping[str, Any]) -> list[Finding]:
    """E2: quotes attached to a DCF run are exact substrings from the issuer's passage with the right speaker."""
    raw = detail.get("quotes")
    if raw is None:
        source = cast(dict[str, Any], detail.get("source") or {})
        raw = source.get("quotes")
    if not isinstance(raw, list) or not raw:
        return []
    quotes = cast(list[dict[str, Any]], raw)
    ids: list[int] = []
    for item in quotes:
        pid = item.get("passage_id")
        if isinstance(pid, int):
            ids.append(pid)
        elif isinstance(item.get("cite"), str) and (
            m := _PASSAGE_CITE.fullmatch(str(item["cite"]))
        ):
            ids.append(int(m[1]))
    passages = {int(p["id"]): p for p in store.passages(ids=sorted(set(ids)))}
    issuer_id = store.issuer_id(ticker)
    doc_ids = sorted({int(p["document_id"]) for p in passages.values() if p["document_id"]})
    docs = {int(d["id"]): d for d in store.documents_by_id(doc_ids)} if doc_ids else {}
    findings: list[Finding] = []
    for idx, item in enumerate(quotes):
        addr = (f"run:quotes:{idx}",)
        pid = item.get("passage_id")
        if not isinstance(pid, int) and isinstance(item.get("cite"), str):
            m = _PASSAGE_CITE.fullmatch(str(item["cite"]))
            pid = int(m[1]) if m else None
        row = passages.get(pid) if isinstance(pid, int) else None
        if row is None:
            findings.append(
                Finding(
                    "E2", "block", addr, f"Quote cites unknown passage {item.get('cite') or pid!r}"
                )
            )
            continue
        doc = docs.get(int(row["document_id"])) if row["document_id"] else None
        doc_issuer = doc["issuer_id"] if doc is not None else None
        if issuer_id is not None and (doc_issuer is None or int(doc_issuer) != issuer_id):
            findings.append(
                Finding(
                    "E2",
                    "block",
                    addr,
                    f"Quote passage [p:{pid}] belongs to another issuer",
                )
            )
            continue
        wanted_speaker = _norm_ws(str(item.get("speaker") or "")).lower()
        actual_speaker = _norm_ws(str(row["speaker"] or "")).lower()
        if wanted_speaker and actual_speaker and wanted_speaker != actual_speaker:
            findings.append(
                Finding(
                    "E2",
                    "block",
                    addr,
                    f"Quote speaker {item.get('speaker')!r} disagrees with passage speaker {row['speaker']!r}",
                )
            )
        excerpt = _norm_ws(str(item.get("quote") or ""))
        if not excerpt or excerpt not in _norm_ws(str(row["text"] or "")):
            findings.append(
                Finding("E2", "block", addr, f"Quote is not an exact match in passage [p:{pid}]")
            )
    return findings


_WC_PAIRS: tuple[tuple[str, str, str], ...] = (
    ("inventory", "open:inventory_m", "inventory_pct"),
    ("receivables", "open:receivables_m", "receivables_pct"),
    ("payables", "open:payables_m", "payables_pct"),
)
_WC_RATIO_HIGH, _WC_RATIO_LOW = 2.0, 0.5
_WC_MIN_DELTA = 0.01  # >1% of revenue shift
_OTHER_OP_LIMIT = 0.005  # ±0.5% persistent other_operating_pct in Y5/Y10


def working_capital_findings(
    engine: str,
    inputs: Mapping[str, Any],
    outputs: Mapping[str, Any],
    detail: Mapping[str, Any],
) -> list[Finding]:
    """W4: symmetric warning when Y1 working-capital ratios jump >2x/<0.5x from opening balance
    sheet (>1% of rev delta) or ``other_operating_pct`` stays >= ±0.5% in Y5/Y10."""
    if engine not in dcf_drivers.ENGINES:
        return []
    rows = cast(list[dict[str, Any]], outputs.get("rows") or [])
    y1_rev = rows[0].get("revenue") if rows else None
    if not is_number(y1_rev) or float(y1_rev) <= 0:
        return []
    # Match opening balance sheet to last closed fiscal year revenue when available
    open_rev: float = float(y1_rev)
    hist = detail.get("history")
    if isinstance(hist, dict):
        for r in cast(list[dict[str, Any]], hist.get("rows") or []):
            if r.get("key") == "revenue":
                fy0 = cast(dict[str, Any], (r.get("cells") or {}).get("fy_0") or {}).get("value")
                if is_number(fy0) and float(fy0) > 0:
                    open_rev = float(fy0)
                break
    findings: list[Finding] = []
    for label, open_key, pct_key in _WC_PAIRS:
        open_val = inputs.get(open_key)
        y1_pct = inputs.get(f"{pct_key}:1", inputs.get(pct_key))
        if not (is_number(open_val) and is_number(y1_pct)):
            continue
        open_ratio = float(open_val) / open_rev
        y1_ratio = float(y1_pct)
        if open_ratio <= 0 or abs(y1_ratio - open_ratio) <= _WC_MIN_DELTA:
            continue
        mult = y1_ratio / open_ratio
        if mult > _WC_RATIO_HIGH or mult < _WC_RATIO_LOW:
            findings.append(
                Finding(
                    "W4",
                    "flag",
                    (f"run:inputs:{pct_key}:1",),
                    f"Y1 {label} ratio ({y1_ratio:.1%} of rev) shifts {mult:.2f}x vs opening "
                    f"balance sheet ({open_ratio:.1%} of FY0 rev); verify against latest 10-Q",
                )
            )
    for yr in (5, 10):
        val = inputs.get(f"other_operating_pct:{yr}", inputs.get("other_operating_pct"))
        if is_number(val) and abs(float(val)) >= _OTHER_OP_LIMIT:
            findings.append(
                Finding(
                    "W4",
                    "flag",
                    (f"run:inputs:other_operating_pct:{yr}",),
                    f"Persistent other_operating_pct in Y{yr} ({float(val):+.1%} of rev) "
                    "materially shifts long-run FCF; verify cash-flow basis",
                )
            )
    return findings


def _has_credit_sleeve(engine: str, inputs: Mapping[str, Any]) -> bool:
    return (
        engine == "driver:take_rate"
        and bool(inputs.get("overlay"))
        and float(inputs.get("open:credit_book_m") or 0.0) > 0
    )


def _check_credit_sleeve(
    engine: str, inputs: Mapping[str, Any], outputs: Mapping[str, Any]
) -> list[Finding]:
    """C1 (missing allowance on provisioning credit book), C2 (thin net-loan cover), C3 (negative implied write-offs)."""
    if not _has_credit_sleeve(engine, inputs):
        return []
    from kernel.dcf_archetypes import YEARS, yearly

    findings: list[Finding] = []
    rows = cast(list[dict[str, Any]], outputs.get("rows") or [])
    has_provisions = any(float(r.get("credit_losses") or 0.0) > 0 for r in rows)
    allow_rates = [float(yearly(inputs, "credit_allowance_pct", y)) for y in range(1, YEARS + 1)]
    funded_rates = [float(yearly(inputs, "credit_funded_share", y)) for y in range(1, YEARS + 1)]
    if has_provisions and max(allow_rates, default=0.0) == 0.0:
        findings.append(
            Finding(
                "C1",
                "flag",
                ("run:inputs:credit_allowance_pct",),
                "Credit book has positive provisions without credit_allowance_pct; gross book "
                "growth plus full provision double-counts allowance build in owner_ufcf",
            )
        )
    tight = [
        y + 1
        for y, (a, f_sh) in enumerate(zip(allow_rates, funded_rates, strict=True))
        if a + f_sh > 0.95
    ]
    if tight:
        findings.append(
            Finding(
                "C2",
                "flag",
                (f"run:inputs:credit_funded_share:{tight[0]}",),
                f"Credit debt funding plus allowance exceeds 95% of gross loans in year {tight[0]} "
                "(thin net-loan covenant coverage)",
            )
        )
    if max(allow_rates, default=0.0) > 0.0:
        per_case = outputs.get("credit_min_implied_writeoffs")
        if not isinstance(per_case, Mapping):
            try:
                per_case = dcf_drivers.credit_min_implied_writeoffs(inputs)
            except (KeyError, TypeError, ValueError):
                per_case = None
        if isinstance(per_case, Mapping):
            for case in ("base", "bear", "bull"):
                raw_entry = cast(Mapping[str, Any], per_case).get(case)
                if not isinstance(raw_entry, Mapping):
                    continue
                entry = cast(Mapping[str, Any], raw_entry)
                amt = entry.get("amount")
                yr = entry.get("year")
                if is_number(amt) and float(amt) < -1e-6 and isinstance(yr, int):
                    cell = (f"run:rows:y{yr}",) if case == "base" else (f"run:{case}:rows:y{yr}",)
                    findings.append(
                        Finding(
                            "C3",
                            "flag",
                            cell,
                            f"Allowance build exceeds credit provision in {case} year {yr} "
                            "(implies negative loan write-offs)",
                        )
                    )
        elif rows:
            open_allow = inputs.get("open:credit_allowance_m")
            prev_allow = (
                float(open_allow)
                if is_number(open_allow)
                else float(inputs["open:credit_book_m"]) * allow_rates[0]
            )
            for idx, r in enumerate(rows):
                cur_allow = float(r.get("credit_allowance") or 0.0)
                prov = float(r.get("credit_losses") or 0.0)
                if prov - (cur_allow - prev_allow) < -1e-6:
                    findings.append(
                        Finding(
                            "C3",
                            "flag",
                            (f"run:rows:y{idx + 1}",),
                            f"Allowance build exceeds credit provision in base year {idx + 1} "
                            "(implies negative loan write-offs)",
                        )
                    )
                    break
                prev_allow = cur_allow
    return findings


def _check_credit_stub(
    engine: str, inputs: Mapping[str, Any], outputs: Mapping[str, Any]
) -> list[Finding]:
    """C4: the reported credit cash must be comparable with the year-1 credit_cash line."""
    rows = cast(list[dict[str, Any]], outputs.get("rows") or [])
    ytd = inputs.get(dcf_drivers.CREDIT_CASH)
    if (
        engine != "driver:take_rate"
        or not inputs.get("overlay")
        or float(inputs.get("open:credit_book_m") or 0.0) <= 0
        or not rows
        or not is_number(ytd)
        or not float(inputs.get("ytd:quarters") or 0.0)
    ):
        return []
    cell = (f"run:inputs:{dcf_drivers.CREDIT_CASH}",)
    full = float(rows[0].get("credit_cash") or 0.0)
    addback = inputs.get(dcf_drivers.CREDIT_PROVISION_ADDBACK)
    if not is_number(addback):
        return [
            Finding(
                "C4",
                "flag",
                cell,
                f"Credit cash basis not stated: raw year-1 residual {full - float(ytd):+,.0f}m; "
                f"set {dcf_drivers.CREDIT_PROVISION_ADDBACK} "
                "(0 if OCF is already net of provision)",
            )
        ]
    stub = full - (float(ytd) + float(addback))
    if full * stub < 0 and abs(stub) > 0.25 * abs(full):
        return [
            Finding(
                "C4",
                "flag",
                cell,
                f"Like-for-like credit cash still to come ({stub:+,.0f}m) reverses the "
                f"full-year sign ({full:+,.0f}m); verify the YTD basis",
            )
        ]
    return []


# --- Damodaran corporate-finance pillars (T1-T6, R1-R6, D1-D6, K1-K6, N1-N5, X1-X4) ----------

_PRIMARY_CITE = re.compile(r"\[[fp]:(\d+)\]")
# Currencies pegged to USD monetary policy (for D1 interest-rate match; NOT 1:1 FX parity).
_USD_PEGGED = frozenset({"HKD", "AED", "SAR", "QAR"})
# Currencies trading at 1:1 parity with USD (exempt from D3 fx_to_usd == 1.0 check).
_USD_PARITY = frozenset({"USD", "PAN", "ECU", "BMD", "BSD", "PAB"})
_CURRENCY_RF_BANDS: dict[str, tuple[float, float, float]] = {
    "USD": (0.025, 0.043, 0.065),
    "EUR": (0.012, 0.026, 0.048),
    "CHF": (0.000, 0.008, 0.025),
    "JPY": (0.000, 0.012, 0.028),
    "DKK": (0.012, 0.026, 0.048),
    "GBP": (0.025, 0.044, 0.065),
    "TWD": (0.008, 0.016, 0.032),
    "CNY": (0.012, 0.022, 0.042),
    "HKD": (0.020, 0.038, 0.060),
    "CAD": (0.020, 0.035, 0.055),
    "AUD": (0.025, 0.043, 0.065),
    "INR": (0.055, 0.069, 0.095),
    "BRL": (0.080, 0.125, 0.180),
    "MXN": (0.065, 0.098, 0.145),
    "KRW": (0.020, 0.032, 0.055),
    "SEK": (0.015, 0.025, 0.045),
    "NOK": (0.020, 0.038, 0.058),
}


def _norm_rate(val: float) -> float:
    """Normalize percent-stored macro yields (e.g. ``4.84`` -> ``0.0484``)."""
    return val / 100.0 if val > 1.0 else val


def _macro_10y(store: KernelStore | None, ccy: str, on: str | None) -> float | None:
    if store is None:
        return None
    keys = (
        (f"macro:10y_{ccy.lower()}", dcf.US_10Y) if ccy == "USD" else (f"macro:10y_{ccy.lower()}",)
    )
    for key in keys:
        rows = store.series(key, end=on, latest_only=True)
        if rows and rows[0]["value"] is not None:
            raw = float(rows[0]["value"])
            is_pct = str(rows[0]["unit"] or "").lower() in ("percent", "%", "pct")
            return raw / 100.0 if is_pct else _norm_rate(raw)
    return None


def _is_mature(inputs: Mapping[str, Any]) -> bool:
    return str(inputs.get("company_class") or "").lower() == "mature"


def _is_gordon_primary(engine: str, inputs: Mapping[str, Any]) -> bool:
    if engine == "fcff":
        return inputs.get("terminal_method") == "Perpetuity"
    if engine in dcf_drivers.ENGINES:
        return _is_mature(inputs)
    return engine in ("platform_fcfe", "bank_excess_return", "meli_sotp")


def _gordon_g_key(engine: str) -> str:
    if engine in dcf_drivers.ENGINES:
        return "long_run_g"
    return {
        "fcff": "terminal_growth_g",
        "platform_fcfe": "g_term",
        "bank_excess_return": "g_terminal",
        "meli_sotp": "credit_g_term",
    }.get(engine, "terminal_growth_g")


def _gordon_g(engine: str, inputs: Mapping[str, Any]) -> float | None:
    if engine in dcf_drivers.ENGINES:
        raw = inputs.get("long_run_g", dcf_terminal.LONG_RUN_G)
        return float(raw) if is_number(raw) else None
    key = _gordon_g_key(engine)
    raw = inputs.get(key)
    return float(raw) if is_number(raw) else None


def _discount_rate(engine: str, outputs: Mapping[str, Any]) -> float | None:
    if engine in ("platform_fcfe", "bank_excess_return"):
        for k in ("ke", "cost_of_equity"):
            if is_number(outputs.get(k)):
                return float(outputs[k])
        return None
    if engine == "meli_sotp" and is_number(outputs.get("credit_ke")):
        return float(outputs["credit_ke"])
    if is_number(outputs.get("wacc")):
        return float(outputs["wacc"])
    return None


def _case_rows(
    engine: str,
    inputs: Mapping[str, Any],
    outputs: Mapping[str, Any],
    scenarios: Mapping[str, Any],
    case: str,
) -> list[dict[str, Any]]:
    if case == "base":
        return cast(list[dict[str, Any]], outputs.get("rows") or [])
    if engine in dcf_drivers.ENGINES:
        with contextlib.suppress(KeyError, ValueError, TypeError, ZeroDivisionError):
            kind = dcf_drivers.ARCHETYPES[engine.removeprefix(dcf_drivers.PREFIX)]
            f = dcf_drivers._check(inputs, kind)  # pyright: ignore[reportPrivateUsage]
            return dcf_drivers._statement(f, kind, case)  # pyright: ignore[reportPrivateUsage]
    if engine == "fcff":
        with contextlib.suppress(KeyError, ValueError, TypeError, ZeroDivisionError, dcf.DcfError):
            seed_d = dcf.BEAR_SEED if case == "bear" else dcf.BULL_SEED
            deltas = cast(
                Mapping[str, Any],
                cast(dict[str, Any], scenarios.get(case) or {}).get("deltas")
                or {k: inputs.get(f"{case}:{k}", v) for k, v in seed_d.items()},
            )
            shifted = dcf.shift("fcff", inputs, case, deltas)
            return cast(list[dict[str, Any]], dcf.fcff(shifted, include_exit=False)["rows"])
    return []


def _base_implied_g(outputs: Mapping[str, Any]) -> float | None:
    exit10 = _exit_entry(outputs, "base", "10")
    if is_number(exit10.get("implied_g")):
        return float(exit10["implied_g"])
    raw = outputs.get("implied_g")
    if is_number(raw):
        return float(raw)
    if isinstance(raw, Mapping) and is_number(cast(Mapping[str, Any], raw).get("base")):
        return float(cast(Mapping[str, Any], raw)["base"])
    return None


def _y10_nopat_fcf_da_rev(
    engine: str, inputs: Mapping[str, Any], rows: list[dict[str, Any]]
) -> tuple[float, float, float, float] | None:
    if not rows:
        return None
    last = rows[-1]
    rev = float(last.get("revenue") or 0.0)
    if engine in dcf_drivers.ENGINES:
        tax_lr = float(inputs.get("long_run_tax_rate") or 0.0)
        if is_number(last.get("nopat")):
            nopat = float(last["nopat"])
        else:
            profit = float(last.get("profit", last.get("ebit", 0.0)) or 0.0)
            nopat = profit * (1.0 - tax_lr)
        fcf = float(last.get("owner_ufcf") or 0.0)
        da = float(last.get("depreciation") or 0.0)
        return nopat, fcf, da, rev
    if engine == "fcff":
        tax = float(inputs.get("tax_rate") or 0.0)
        term_sbc = (
            0.0
            if inputs.get("margin_basis") == "gaap"
            else float(inputs.get("terminal_sbc_pct") or 0.0)
        )
        ebit_post = float(last.get("ebit") or 0.0) - term_sbc * rev
        nopat = ebit_post * (1.0 - tax)
        fcf = float(last.get("fcf") or 0.0)
        da = float(last.get("da") or 0.0)
        return nopat, fcf, da, rev
    return None


def _has_negative_opening_wc(inputs: Mapping[str, Any]) -> bool:
    open_def = float(inputs.get("open:deferred_revenue_m") or 0.0)
    open_pay = float(inputs.get("open:payables_m") or 0.0)
    open_rec = float(inputs.get("open:receivables_m") or 0.0)
    open_inv = float(inputs.get("open:inventory_m") or 0.0)
    return (open_def + open_pay) > (open_rec + open_inv)


def _check_terminal_pillar(
    engine: str,
    inputs: Mapping[str, Any],
    outputs: Mapping[str, Any],
    scenarios: Mapping[str, Any],
    store: KernelStore | None,
    rep_ccy: str,
    on: str | None,
) -> list[Finding]:
    """Pillar 1 (T1-T6): terminal growth, reinvestment law, CapEx>=D&A, RONIC, TV share, hand-off."""
    findings: list[Finding] = []
    rows = cast(list[dict[str, Any]], outputs.get("rows") or [])
    wacc = _discount_rate(engine, outputs)
    raw_rf = inputs.get("risk_free_rate")
    rf: float | None = float(raw_rf) if is_number(raw_rf) else _macro_10y(store, rep_ccy, on)
    crp = max(0.0, float(inputs.get("country_risk_premium") or 0.0))

    # T1: Perpetual growth ceiling (always check g >= wacc/ke - 50bp even if r_f is absent;
    # apply low-rate 1.5% floor & EM CRP adjustment consistently across block/escalate/flag)
    rf_floor = max(rf, 0.015) if rf is not None else None
    rf_cap = (rf_floor + crp) if rf_floor is not None else None
    if _is_gordon_primary(engine, inputs):
        g = _gordon_g(engine, inputs)
        g_addr = (f"run:inputs:{_gordon_g_key(engine)}",)
        if is_number(g):
            if wacc is not None and g >= wacc - 0.005:
                findings.append(
                    Finding(
                        "T1",
                        "block",
                        g_addr,
                        f"Gordon perpetual growth {g:.2%} is within 50bp of discount rate {wacc:.2%}",
                    )
                )
            elif rf_floor is not None and rf_cap is not None:
                if g > max(rf_floor + 0.005, 0.045) + crp:
                    findings.append(
                        Finding(
                            "T1",
                            "block",
                            g_addr,
                            f"Gordon perpetual growth {g:.2%} exceeds ceiling (r_f {rf:.2%}, WACC {wacc or 0.0:.2%})",
                        )
                    )
                elif g > rf_cap + 0.0025:
                    findings.append(
                        Finding(
                            "T1",
                            "escalate",
                            g_addr,
                            f"Gordon perpetual growth {g:.2%} exceeds r_f + CRP + 25bp ({rf_cap + 0.0025:.2%})",
                        )
                    )
                elif g > rf_cap:
                    findings.append(
                        Finding(
                            "T1",
                            "flag",
                            g_addr,
                            f"Gordon perpetual growth {g:.2%} slightly exceeds r_f + CRP ({rf_cap:.2%})",
                        )
                    )
    else:
        ig = _base_implied_g(outputs)
        if is_number(ig):
            if wacc is not None and ig >= wacc - 0.005:
                findings.append(
                    Finding(
                        "T1",
                        "block",
                        ("run:exit:base:10",),
                        f"Year-10 implied perpetual growth {ig:.2%} breaches discount rate {wacc:.2%}",
                    )
                )
            elif rf_cap is not None:
                if ig > rf_cap + 0.03:
                    findings.append(
                        Finding(
                            "T1",
                            "block",
                            ("run:exit:base:10",),
                            f"Year-10 implied perpetual growth {ig:.2%} breaches ceiling "
                            f"(r_f+CRP+300bp={rf_cap + 0.03:.2%}, WACC={wacc or 0.0:.2%})",
                        )
                    )
                elif ig > rf_cap + 0.015:
                    findings.append(
                        Finding(
                            "T1",
                            "escalate",
                            ("run:exit:base:10",),
                            f"Year-10 implied perpetual growth {ig:.2%} exceeds r_f + CRP + 150bp "
                            f"({rf_cap + 0.015:.2%})",
                        )
                    )
                elif ig > rf_cap:
                    findings.append(
                        Finding(
                            "T1",
                            "flag",
                            ("run:exit:base:10",),
                            f"Year-10 implied perpetual growth {ig:.2%} exceeds r_f + CRP ({rf_cap:.2%})",
                        )
                    )

    # T2: Fundamental Reinvestment Law (g = RR * RONIC) — applies to Gordon Perpetuity TV.
    # Note: driver:* mature Gordon TV analytically enforces RR = g / ronic via gordon_value(),
    # whereas fcff Perpetuity directly capitalizes Year-10 FCF forever.
    gordon = _is_gordon_primary(engine, inputs)
    y10 = _y10_nopat_fcf_da_rev(engine, inputs, rows)
    if gordon and y10 is not None:
        nopat_10, fcf_10, da_10, rev_10 = y10
        driver_mature = engine in dcf_drivers.ENGINES
        g_t2 = _gordon_g(engine, inputs)
        if g_t2 is None and is_number(inputs.get("long_run_g")):
            g_t2 = float(inputs["long_run_g"])
        if nopat_10 > 0 and g_t2 is not None and g_t2 > 0.005:
            # Only treat fcff Perpetuity as analytical KVD Gordon when the engine actually
            # computed KVD TV (outputs["terminal_tv_basis"] == "kvd_gordon"), so legacy
            # RULES 1-2 raw-FCF Perpetuity runs carrying an unused "ronic" still get checked.
            if driver_mature or (
                engine == "fcff" and gordon and outputs.get("terminal_tv_basis") == "kvd_gordon"
            ):
                # Analytical Gordon TV uses RR = g / ronic; verify RR sits in (0, 1).
                eff_t2: Mapping[str, Any] = (
                    cast(Mapping[str, Any], outputs["ronic_effective"])
                    if isinstance(outputs.get("ronic_effective"), Mapping)
                    else {}
                )
                ronic_m = (
                    float(inputs["base:ronic"])
                    if is_number(inputs.get("base:ronic"))
                    else (
                        float(eff_t2["base"])
                        if is_number(eff_t2.get("base"))
                        else float(inputs.get("ronic", dcf_terminal.RONIC))
                    )
                )
                g_cell = (
                    "run:inputs:terminal_growth_g" if engine == "fcff" else "run:inputs:long_run_g"
                )
                if ronic_m <= g_t2 or ronic_m <= 0.0 or (g_t2 / ronic_m) >= 1.0:
                    findings.append(
                        Finding(
                            "T2",
                            "block",
                            ("run:inputs:ronic", g_cell),
                            f"Mature Gordon reinvestment rate g/RONIC ({g_t2:.2%}/{ronic_m:.1%}) must sit in (0%, 100%)",
                        )
                    )
                if driver_mature:
                    for c_rk in ("bear", "bull"):
                        ck = f"{c_rk}:ronic"
                        if is_number(inputs.get(ck)):
                            cr = float(inputs[ck])
                            if cr <= g_t2 or cr <= 0.0 or (g_t2 / cr) >= 1.0:
                                findings.append(
                                    Finding(
                                        "T2",
                                        "block",
                                        (f"run:inputs:{ck}", g_cell),
                                        f"{c_rk.capitalize()} Gordon reinvestment rate g/RONIC ({g_t2:.2%}/{cr:.1%}) must sit in (0%, 100%)",
                                    )
                                )
            else:
                reinv_10 = nopat_10 - fcf_10
                rr_10 = reinv_10 / nopat_10
                neg_wc = _has_negative_opening_wc(inputs)
                asset_light = rev_10 > 0 and (da_10 / rev_10) < 0.02
                rd_10 = float(rows[-1].get("research_development") or 0.0)
                if (
                    rd_10 == 0.0
                    and rev_10 > 0
                    and is_number(inputs.get("base:research_development:y10"))
                ):
                    rd_10 = rev_10 * float(inputs["base:research_development:y10"])
                rd_soft = rd_10 > 0 and (reinv_10 + 0.30 * rd_10) > 0
                soft_guard = (neg_wc or asset_light or rd_soft) and rr_10 > -0.10
                if rr_10 <= 0.0:
                    sev = "escalate" if soft_guard else "block"
                    findings.append(
                        Finding(
                            "T2",
                            sev,
                            ("run:rows:y10",),
                            f"Terminal reinvestment rate {rr_10:.1%} is non-positive while perpetual "
                            f"growth is {g_t2:.2%} (FCF >= NOPAT violates g = RR * RONIC)",
                        )
                    )
                elif gordon:
                    imp_ronic = g_t2 / rr_10
                    if imp_ronic > 1.0:
                        sev = "escalate" if soft_guard else "block"
                        findings.append(
                            Finding(
                                "T2",
                                sev,
                                ("run:rows:y10",),
                                f"Gordon terminal growth {g_t2:.2%} with reinvestment rate {rr_10:.1%} "
                                f"implies RONIC of {imp_ronic:.0%} (> 100%)",
                            )
                        )
                    elif imp_ronic > 0.60:
                        findings.append(
                            Finding(
                                "T2",
                                "escalate",
                                ("run:rows:y10",),
                                f"Gordon terminal growth {g_t2:.2%} with reinvestment rate {rr_10:.1%} "
                                f"implies RONIC of {imp_ronic:.0%} (> 60%)",
                            )
                        )

    # T3: Steady-state CapEx >= D&A
    if y10 is not None and rows:
        _, _, da_10, rev_10 = y10
        capex_10 = float(rows[-1].get("capex") or 0.0)
        g_t3 = (
            _gordon_g(engine, inputs)
            if _is_gordon_primary(engine, inputs)
            else _base_implied_g(outputs)
        )
        if g_t3 is None and len(rows) >= 2 and float(rows[-2].get("revenue") or 0.0) > 0:
            g_t3 = rev_10 / float(rows[-2]["revenue"]) - 1.0
        if (
            g_t3 is not None
            and g_t3 > 0.005
            and rev_10 > 0
            and da_10 > 0
            and (da_10 / rev_10) >= 0.015
        ):
            ratio = capex_10 / da_10
            if ratio < 0.85:
                findings.append(
                    Finding(
                        "T3",
                        "block",
                        ("run:rows:y10",),
                        f"Terminal CapEx/D&A {ratio:.2f}x is below 0.85x while growth is {g_t3:.2%}",
                    )
                )
            elif ratio < 1.0 - 1e-9:
                findings.append(
                    Finding(
                        "T3",
                        "escalate",
                        ("run:rows:y10",),
                        f"Terminal CapEx/D&A {ratio:.2f}x is below 1.00x steady-state replacement",
                    )
                )

    # T4: RONIC bounds & return consistency (supports optional per-case bear/base/bull:ronic
    # and dcf_drivers auto-capped outputs["ronic_effective"])
    raw_ronic = inputs.get("ronic")
    ronic: float | None = (
        float(raw_ronic)
        if is_number(raw_ronic)
        else (dcf_terminal.RONIC if engine in dcf_drivers.ENGINES else None)
    )
    eff_map: Mapping[str, Any] = (
        cast(Mapping[str, Any], outputs["ronic_effective"])
        if isinstance(outputs.get("ronic_effective"), Mapping)
        else {}
    )
    high_bar_t4 = max(0.60, 5.0 * (wacc or 0.0))
    for case_rk in ("bear:ronic", "base:ronic", "bull:ronic"):
        if is_number(inputs.get(case_rk)):
            cv = float(inputs[case_rk])
            if cv <= 0.0 or cv > 1.0:
                findings.append(
                    Finding(
                        "T4",
                        "block",
                        (f"run:inputs:{case_rk}",),
                        f"Assumed {case_rk} {cv:.1%} is outside (0%, 100%]",
                    )
                )
            elif case_rk != "base:ronic" and cv > high_bar_t4:
                findings.append(
                    Finding(
                        "T4",
                        "escalate",
                        (f"run:inputs:{case_rk}",),
                        f"Assumed {case_rk} {cv:.1%} exceeds max(60%, 5x WACC={5.0 * (wacc or 0.0):.1%})",
                    )
                )
    base_ronic: float | None = (
        float(inputs["base:ronic"])
        if is_number(inputs.get("base:ronic"))
        else (float(eff_map["base"]) if is_number(eff_map.get("base")) else ronic)
    )
    bear_ronic: float | None = (
        float(inputs["bear:ronic"])
        if is_number(inputs.get("bear:ronic"))
        else (float(eff_map["bear"]) if is_number(eff_map.get("bear")) else base_ronic)
    )
    if base_ronic is not None:
        if base_ronic <= 0.0 or base_ronic > 1.0:
            if "base:ronic" not in inputs:
                findings.append(
                    Finding(
                        "T4",
                        "block",
                        ("run:inputs:ronic",),
                        f"Assumed RONIC {base_ronic:.1%} is outside (0%, 100%]",
                    )
                )
        else:
            high_bar = high_bar_t4
            if base_ronic > high_bar:
                # Capitalize R&D proxy (+3x R&D) for R&D-heavy asset-light firms before escalating
                rd_exempt = False
                if rows and y10 is not None:
                    nopat_10, _, _, rev_10 = y10
                    rd_10 = float(rows[-1].get("research_development") or 0.0)
                    if (
                        rd_10 == 0.0
                        and rev_10 > 0
                        and is_number(inputs.get("base:research_development:y10"))
                    ):
                        rd_10 = rev_10 * float(inputs["base:research_development:y10"])
                    cap_10 = float(rows[-1].get("capital") or 0.0)
                    if rd_10 > 0.05 * rev_10 and (cap_10 + 3.0 * rd_10) > 0:
                        adj_roic = nopat_10 / (cap_10 + 3.0 * rd_10)
                        rd_exempt = adj_roic <= 0.60
                if not rd_exempt:
                    findings.append(
                        Finding(
                            "T4",
                            "escalate",
                            ("run:inputs:ronic",),
                            f"Assumed RONIC {base_ronic:.1%} exceeds max(60%, 5x WACC={5.0 * (wacc or 0.0):.1%})",
                        )
                    )
            ncr = outputs.get("new_capital_return")
            base_inc: float | None = None
            bear_inc: float | None = None
            if isinstance(ncr, Mapping):
                ncr_map = cast(Mapping[str, Any], ncr)
                if is_number(ncr_map.get("base")):
                    base_inc = float(ncr_map["base"])
                if is_number(ncr_map.get("bear")):
                    bear_inc = float(ncr_map["bear"])
            elif is_number(ncr):
                base_inc = float(ncr)
            late_map: Mapping[str, Any] = (
                cast(Mapping[str, Any], outputs["late_capital_return"])
                if isinstance(outputs.get("late_capital_return"), Mapping)
                else {}
            )
            fade_map: Mapping[str, Any] = (
                cast(Mapping[str, Any], outputs["capex_intensity_fade"])
                if isinstance(outputs.get("capex_intensity_fade"), Mapping)
                else {}
            )

            def _stage_roic_supports(
                case_name: str,
                case_ronic_val: float,
                case_rows_in: list[dict[str, Any]],
            ) -> tuple[str | None, float | None]:
                """Whether heavy early buildout/CIP fade + mature Y6-Y10 incremental ROIC
                and steady-state Y10 operating ROIC support ``case_ronic_val`` despite
                depressed 10Y blended incremental ROIC. Returns ``('flag' | 'escalate' | None, late_val)``."""
                if wacc is None:
                    return None, None
                tax_rate = (
                    float(inputs["long_run_tax_rate"])
                    if is_number(inputs.get("long_run_tax_rate"))
                    else 0.21
                )

                def _row_nopat(r: Mapping[str, Any]) -> float | None:
                    if is_number(r.get("nopat")):
                        return float(r["nopat"])
                    if is_number(r.get("profit")):
                        return float(r["profit"]) * (1.0 - tax_rate)
                    return None

                raw_late = late_map.get(case_name)
                late_val: float | None = float(raw_late) if is_number(raw_late) else None
                if late_val is None and len(case_rows_in) >= 6:
                    c0 = case_rows_in[0].get("capital")
                    c4 = case_rows_in[3].get("capital")
                    c9 = case_rows_in[-2].get("capital")
                    n5, n10 = _row_nopat(case_rows_in[4]), _row_nopat(case_rows_in[-1])
                    if is_number(c4) and is_number(c9) and n5 is not None and n10 is not None:
                        c4_f, c9_f = float(c4), float(c9)
                        added_late = c9_f - c4_f
                        total_added = (c9_f - float(c0)) if is_number(c0) else added_late
                        min_late_cap = max(0.05 * max(c4_f, 0.0), 0.10 * max(total_added, 0.0))
                        if added_late > 0 and added_late >= min_late_cap:
                            late_val = (n10 - n5) / added_late
                if late_val is None or late_val < wacc:
                    return None, late_val

                # Anchor with steady-state Y10 operating ROIC (closes CIP-lag misattribution):
                y10_roic: float | None = None
                if case_rows_in:
                    raw_y10 = case_rows_in[-1].get("return_on_capital")
                    if is_number(raw_y10):
                        y10_roic = float(raw_y10)
                    elif len(case_rows_in) >= 2:
                        n10 = _row_nopat(case_rows_in[-1])
                        c9 = case_rows_in[-2].get("capital")
                        if n10 is not None and is_number(c9) and float(c9) > 0:
                            y10_roic = n10 / float(c9)
                if y10_roic is None or y10_roic < wacc:
                    return None, late_val

                # Require material early buildout/CIP CapEx intensity (>= 10% early CapEx/rev
                # and >= 5pp fade to mature Y8-Y10); never override an explicit raw_fade < 0.05.
                early_cx = [
                    float(r.get("capex") or 0.0) / float(r["revenue"])
                    for r in case_rows_in[:3]
                    if float(r.get("revenue") or 0.0) > 0
                ]
                late_cx = [
                    float(r.get("capex") or 0.0) / float(r["revenue"])
                    for r in case_rows_in[-3:]
                    if float(r.get("revenue") or 0.0) > 0
                ]
                e_avg = (sum(early_cx) / len(early_cx)) if early_cx else None
                raw_fade = fade_map.get(case_name)
                if is_number(raw_fade):
                    fade_val: float | None = float(raw_fade)
                elif e_avg is not None and late_cx:
                    fade_val = e_avg - (sum(late_cx) / len(late_cx))
                else:
                    fade_val = None
                if fade_val is None or fade_val < 0.05:
                    return None, late_val
                if e_avg is not None and e_avg < 0.10:
                    return None, late_val

                # Support tier: tight (+5pp / 1.25x on both late incremental & Y10 steady-state
                # ROIC) -> informational flag; moderate (+15pp / 1.5x) -> escalate; else unsupported.
                tight = case_ronic_val <= max(late_val + 0.05, 1.25 * late_val) and (
                    case_ronic_val <= max(y10_roic + 0.05, 1.25 * y10_roic)
                )
                if tight:
                    return "flag", late_val
                moderate = case_ronic_val <= max(late_val + 0.15, 1.5 * late_val) and (
                    case_ronic_val <= max(y10_roic + 0.15, 1.5 * y10_roic)
                )
                return ("escalate" if moderate else None), late_val

            if base_inc is not None and wacc is not None:
                base_cip_tier, base_late = _stage_roic_supports("base", base_ronic, rows)
                if base_inc < wacc and base_ronic > max(wacc + 0.05, 2.0 * max(base_inc, 0.0)):
                    if base_cip_tier is not None and base_late is not None:
                        findings.append(
                            Finding(
                                "T4",
                                base_cip_tier,
                                ("run:inputs:ronic", "run:outputs:new_capital_return"),
                                f"Stage-varying ROIC (heavy buildout/CIP fade): 10Y blended base "
                                f"incremental ROIC {base_inc:.1%} is depressed by early buildout "
                                f"while mature Y6-Y10 incremental ROIC ({base_late:.1%}) supports "
                                f"RONIC ({base_ronic:.1%})",
                            )
                        )
                    else:
                        findings.append(
                            Finding(
                                "T4",
                                "block",
                                ("run:inputs:ronic", "run:outputs:new_capital_return"),
                                f"Base incremental ROIC {base_inc:.1%} is below WACC {wacc:.1%} "
                                f"while RONIC assumes {base_ronic:.1%}",
                            )
                        )
                elif (
                    (base_ronic - base_inc) > 0.15 and base_inc > 0 and base_ronic > 1.5 * base_inc
                ):
                    if base_cip_tier == "flag" and base_late is not None:
                        findings.append(
                            Finding(
                                "T4",
                                "flag",
                                ("run:inputs:ronic", "run:outputs:new_capital_return"),
                                f"Stage-varying ROIC (heavy buildout/CIP fade): 10Y blended base "
                                f"incremental ROIC {base_inc:.1%} trails RONIC {base_ronic:.1%} "
                                f"while mature Y6-Y10 incremental ROIC is {base_late:.1%}",
                            )
                        )
                    else:
                        findings.append(
                            Finding(
                                "T4",
                                "escalate",
                                ("run:inputs:ronic", "run:outputs:new_capital_return"),
                                f"Assumed RONIC {base_ronic:.1%} exceeds realized base incremental ROIC "
                                f"{base_inc:.1%} by > 15pp and > 1.5x",
                            )
                        )
            if (
                bear_inc is not None
                and bear_ronic is not None
                and bear_ronic > 0.0
                and bear_ronic <= 1.0
                and wacc is not None
                and bear_inc < wacc
                and bear_ronic > max(wacc + 0.05, 2.0 * max(bear_inc, 0.0))
            ):
                bear_rows_t4 = _case_rows(engine, inputs, outputs, scenarios, "bear")
                bear_cip_tier, bear_late = _stage_roic_supports("bear", bear_ronic, bear_rows_t4)
                if bear_cip_tier is not None and bear_late is not None:
                    findings.append(
                        Finding(
                            "T4",
                            bear_cip_tier,
                            ("run:inputs:ronic", "run:outputs:new_capital_return"),
                            f"Stage-varying ROIC (heavy buildout/CIP fade): 10Y blended bear "
                            f"incremental ROIC {bear_inc:.1%} is depressed by early buildout "
                            f"while mature Y6-Y10 incremental ROIC ({bear_late:.1%}) supports "
                            f"RONIC ({bear_ronic:.1%})",
                        )
                    )
                else:
                    # Shared scalar RONIC with healthy base inc_ROIC >= WACC -> escalate (not block)
                    shared_scalar_ok = (
                        "bear:ronic" not in inputs and base_inc is not None and base_inc >= wacc
                    )
                    findings.append(
                        Finding(
                            "T4",
                            "escalate" if shared_scalar_ok else "block",
                            ("run:inputs:ronic", "run:outputs:new_capital_return"),
                            f"Bear incremental ROIC {bear_inc:.1%} is below WACC {wacc:.1%} "
                            f"while {'shared ' if 'bear:ronic' not in inputs else ''}RONIC assumes {bear_ronic:.1%}",
                        )
                    )

    # T5: Terminal value share & thin-residual EV
    ev = outputs.get("operating_value_m")
    pv_tv = outputs.get("pv_terminal_m")
    if not is_number(pv_tv) and is_number(ev) and is_number(outputs.get("terminal_share")):
        pv_tv = float(ev) * float(outputs["terminal_share"])
    if is_number(ev) and is_number(pv_tv):
        ev_f, pv_tv_f = float(ev), float(pv_tv)
        if ev_f <= 0 and pv_tv_f > 0:
            findings.append(
                Finding(
                    "T5",
                    "block",
                    ("run:outputs:operating_value_m", "run:outputs:pv_terminal_m"),
                    f"Non-positive enterprise value ({ev_f:,.1f}m) despite positive PV of terminal value ({pv_tv_f:,.1f}m)",
                )
            )
        elif ev_f > 0:
            tv_share = pv_tv_f / ev_f
            if tv_share > 1.25:
                findings.append(
                    Finding(
                        "T5",
                        "block",
                        ("run:outputs:terminal_share",),
                        f"Terminal value share {tv_share:.1%} exceeds 125% (explicit cash burn manufactures phantom EV)",
                    )
                )
            elif tv_share > 0.95 or (_is_mature(inputs) and tv_share > 0.85):
                findings.append(
                    Finding(
                        "T5",
                        "escalate",
                        ("run:outputs:terminal_share",),
                        f"Terminal value share {tv_share:.1%} is elevated",
                    )
                )
            elif tv_share > 0.88:
                findings.append(
                    Finding(
                        "T5",
                        "flag",
                        ("run:outputs:terminal_share",),
                        f"Terminal value share {tv_share:.1%} is above 88%",
                    )
                )

    # T6: Terminal hand-off continuity (upgrades W6 across all cases)
    if engine in dcf_drivers.ENGINES or engine == "fcff":
        for case in _CASES:
            exit10 = _exit_entry(outputs, case, "10")
            ig = exit10.get("implied_g")
            if not is_number(ig) and case == "base":
                ig = _base_implied_g(outputs)
            g10 = exit10.get("revenue_growth")
            if not is_number(g10):
                c_rows = _case_rows(engine, inputs, outputs, scenarios, case)
                if len(c_rows) >= 2 and float(c_rows[-2].get("revenue") or 0.0) > 0:
                    g10 = float(c_rows[-1]["revenue"]) / float(c_rows[-2]["revenue"]) - 1.0
            if is_number(ig) and is_number(g10):
                diff = float(ig) - float(g10)
                addr = (f"run:exit:{case}:10",)
                if diff > 0.03 + 1e-9:
                    findings.append(
                        Finding(
                            "T6",
                            "block",
                            addr,
                            f"{case.capitalize()} implied perpetual growth {float(ig):.2%} "
                            f"re-accelerates +{diff * 100:.1f}pp above Year-10 revenue growth {float(g10):.2%}",
                        )
                    )
                elif diff > 0.015 + 1e-9:
                    findings.append(
                        Finding(
                            "T6",
                            "escalate",
                            addr,
                            f"{case.capitalize()} implied perpetual growth {float(ig):.2%} "
                            f"exceeds Year-10 revenue growth {float(g10):.2%} by +{diff * 100:.1f}pp",
                        )
                    )
                elif diff > 0.005 + 1e-9:
                    findings.append(
                        Finding(
                            "T6",
                            "flag",
                            addr,
                            f"{case.capitalize()} implied perpetual growth {float(ig):.2%} "
                            f"exceeds Year-10 revenue growth {float(g10):.2%} by +{diff * 100:.1f}pp",
                        )
                    )
            elif case == "bear" and engine in dcf_drivers.ENGINES and ig is None:
                # When Bear RONIC is auto-capped at WACC (no implied_g root), guard Bear exit
                # multiple against fade_high so absurd Bear multiples cannot silently clear T6.
                addr = (f"run:exit:{case}:10",)
                fh_bear = cast(Mapping[str, Any], outputs.get("fade_high") or {}).get("bear")
                bm = exit10.get("exit_multiple")
                if (
                    is_number(fh_bear)
                    and float(fh_bear) > 0
                    and is_number(bm)
                    and float(bm) > 1.25 * float(fh_bear)
                ):
                    findings.append(
                        Finding(
                            "T6",
                            "escalate",
                            addr,
                            f"Bear exit multiple ({float(bm):.1f}x) exceeds 1.25x zero-NPV "
                            f"fade ceiling ({float(fh_bear):.1f}x) while Bear RONIC <= WACC",
                        )
                    )
        if _is_mature(inputs) and len(rows) >= 2 and float(rows[-2].get("revenue") or 0.0) > 0:
            g10_b = float(rows[-1]["revenue"]) / float(rows[-2]["revenue"]) - 1.0
            g_term = _gordon_g(engine, inputs)
            if g_term is not None and (g10_b - g_term) > 0.10:
                findings.append(
                    Finding(
                        "T6",
                        "escalate",
                        ("run:rows:y10",),
                        f"Mature firm Year-10 growth {g10_b:.1%} drops by >10pp to terminal {g_term:.1%}",
                    )
                )
    return findings


def _intangible_amort_ratio(
    store: KernelStore | None, ticker: str, rep_ccy: str, as_of: str | None
) -> float:
    """Latest recent FY (<= 550 days old) ratio of admitted intangible-asset amortization to
    revenue (0.0 when absent or stale)."""
    if store is None or not ticker:
        return 0.0
    day = as_of or dt.date.today().isoformat()
    ccy = rep_ccy.upper()
    got = [
        f
        for f in facts.get(
            store, ticker, ["fin:amortization_of_intangible_assets", "fin:revenue"], as_of=day
        ).facts
        if f.dims == "{}"
        and f.value is not None
        and f.period_type == "FY"
        and f.period_end <= day
        and (not f.currency or f.currency.upper() == ccy)
    ]
    by_end: dict[str, dict[str, float]] = {}
    for f in got:
        val = dcf_history.scale_millions(f)
        by_end.setdefault(f.period_end, {})[f.metric_key] = (
            abs(val) if f.metric_key == "fin:amortization_of_intangible_assets" else val
        )
    pairs: list[tuple[str, float]] = []
    for end, d in by_end.items():
        if "fin:amortization_of_intangible_assets" not in d or d.get("fin:revenue", 0.0) <= 0:
            continue
        with contextlib.suppress(ValueError):
            if (dt.date.fromisoformat(day[:10]) - dt.date.fromisoformat(end[:10])).days > 550:
                continue
        pairs.append((end, d["fin:amortization_of_intangible_assets"] / d["fin:revenue"]))
    return max(pairs, key=lambda p: p[0])[1] if pairs else 0.0


def _check_reinvestment_pillar(
    engine: str,
    inputs: Mapping[str, Any],
    outputs: Mapping[str, Any],
    *,
    store: KernelStore | None = None,
    ticker: str = "",
    rep_ccy: str = "USD",
    as_of: str | None = None,
) -> list[Finding]:
    """Pillar 2 (R1-R6): cash insolvency, CapEx blowup, PP&E roll-forward, S2C, WC non-negativity, buyback solvency."""
    if engine not in dcf_drivers.ENGINES and engine != "fcff":
        return []
    findings: list[Finding] = []
    rows = cast(list[dict[str, Any]], outputs.get("rows") or [])
    if not rows:
        return []

    # R1: Unfunded cash insolvency
    shares = float(inputs.get("diluted_shares_m") or 0.0)
    price = float(inputs.get("price") or 0.0)
    traded = float(inputs.get("adr_ratio") or 1.0) * float(inputs.get("fx_to_usd") or 1.0)
    mcap = (price / traded) * shares if shares > 0 and price > 0 and traded > 0 else 0.0
    cash_series: list[tuple[int, float]] = []
    if engine in dcf_drivers.ENGINES:
        cash_series = [
            (int(r.get("year") or idx + 1), float(r["cash"]))
            for idx, r in enumerate(rows)
            if is_number(r.get("cash"))
        ]
    elif engine == "fcff" and is_number(inputs.get("cash_m")):
        running = float(inputs["cash_m"]) - float(inputs.get("ytd:fcf_m") or 0.0)
        for idx, r in enumerate(rows):
            running += float(r.get("fcf") or 0.0)
            cash_series.append((int(r.get("year") or idx + 1), running))
    if cash_series:
        min_yr, min_cash = min(cash_series, key=lambda pair: pair[1])
        if min_cash < 0.0:
            deficit = -min_cash
            if deficit > max(100.0, 0.15 * mcap):
                findings.append(
                    Finding(
                        "R1",
                        "block",
                        (f"run:rows:y{min_yr}",),
                        f"Unfunded cash insolvency: year-{min_yr} cash falls to {min_cash:,.1f}m "
                        f"(deficit {deficit:,.1f}m exceeds max(100m, 15% mcap))",
                    )
                )
            elif deficit > max(25.0, 0.05 * mcap):
                findings.append(
                    Finding(
                        "R1",
                        "escalate",
                        (f"run:rows:y{min_yr}",),
                        f"Unfunded cash trough in year {min_yr}: {min_cash:,.1f}m",
                    )
                )
            else:
                findings.append(
                    Finding(
                        "R1",
                        "flag",
                        (f"run:rows:y{min_yr}",),
                        f"Minor negative cash dip in year {min_yr}: {min_cash:,.1f}m",
                    )
                )

    # R2: CapEx intensity & CapEx/D&A blowup
    r2_blocked = False
    y4_plus = [
        (int(r.get("year") or idx + 1), float(r.get("capex") or 0.0) / float(r["revenue"]))
        for idx, r in enumerate(rows)
        if idx >= 3 and float(r.get("revenue") or 0.0) > 0
    ]
    worst_y4 = max(y4_plus, key=lambda pair: pair[1], default=None)
    if worst_y4 is not None and worst_y4[1] > 1.50:
        r2_blocked = True
        findings.append(
            Finding(
                "R2",
                "block",
                (f"run:rows:y{worst_y4[0]}",),
                f"Year-{worst_y4[0]} CapEx/Revenue {worst_y4[1]:.1%} exceeds 150%",
            )
        )
    if not r2_blocked and engine == "fcff" and is_number(inputs.get("capex_y1_m")):
        d0 = float(rows[0].get("da") or 0.0)
        if d0 > 0:
            capex_da0 = float(inputs["capex_y1_m"]) / d0
            max_y4_cr = worst_y4[1] if worst_y4 is not None else 0.0
            if capex_da0 > 4.0 and max_y4_cr > 0.35:
                r2_blocked = True
                findings.append(
                    Finding(
                        "R2",
                        "block",
                        ("run:inputs:capex_y1_m",),
                        f"FCFF linear CapEx/D&A compounding trap: Y1 CapEx/D&A {capex_da0:.1f}x (> 4x) "
                        f"drives Y4+ CapEx/Revenue to {max_y4_cr:.1%}",
                    )
                )
    if not r2_blocked:
        y5_plus = [pair for pair in y4_plus if pair[0] >= 5]
        worst_y5 = max(y5_plus, key=lambda pair: pair[1], default=None)
        if worst_y5 is not None and worst_y5[1] > 0.80:
            findings.append(
                Finding(
                    "R2",
                    "escalate",
                    (f"run:rows:y{worst_y5[0]}",),
                    f"Year-{worst_y5[0]} CapEx/Revenue {worst_y5[1]:.1%} exceeds 80%",
                )
            )
        elif len(rows) >= 10:
            rev4, rev5 = float(rows[3].get("revenue") or 0.0), float(rows[4].get("revenue") or 0.0)
            rev9, rev10 = float(rows[8].get("revenue") or 0.0), float(rows[9].get("revenue") or 0.0)
            if min(rev4, rev5, rev9, rev10) > 0:
                cr5 = float(rows[4].get("capex") or 0.0) / rev5
                cr10 = float(rows[9].get("capex") or 0.0) / rev10
                g5, g10 = rev5 / rev4 - 1.0, rev10 / rev9 - 1.0
                if (cr10 - cr5) > 0.05 and (g5 - g10) > 0.03:
                    findings.append(
                        Finding(
                            "R2",
                            "escalate",
                            ("run:rows:y10",),
                            f"CapEx intensity rises from {cr5:.1%} (Y5) to {cr10:.1%} (Y10) "
                            f"while revenue growth slows from {g5:.1%} to {g10:.1%}",
                        )
                    )

    # R3: D&A <-> Cumulative CapEx / PP&E roll-forward
    da_key = "depreciation" if engine in dcf_drivers.ENGINES else "da"
    if is_number(inputs.get("open:ppe_m")):
        ppe = float(inputs["open:ppe_m"])
        neg_ppe_yr: int | None = None
        for idx, r in enumerate(rows):
            dep = float(r.get(da_key) or 0.0)
            capex = float(r.get("capex") or 0.0)
            ppe = ppe + capex - dep
            if ppe < -1e-6 and neg_ppe_yr is None:
                neg_ppe_yr = idx + 1
        if neg_ppe_yr is not None:
            findings.append(
                Finding(
                    "R3",
                    "block",
                    (f"run:rows:y{neg_ppe_yr}",),
                    f"Net PP&E turns negative in year {neg_ppe_yr} (depreciation exceeds cumulative PP&E + CapEx)",
                )
            )
        else:
            last_dep = float(rows[-1].get(da_key) or 0.0)
            if last_dep > 0 and ppe > 0:
                life = ppe / last_dep
                if life > 100.0:
                    findings.append(
                        Finding(
                            "R3",
                            "block",
                            ("run:rows:y10",),
                            f"Implied PP&E useful life {life:.1f}y exceeds 100 years",
                        )
                    )
                elif life < 1.5 or life > 60.0:
                    findings.append(
                        Finding(
                            "R3",
                            "escalate",
                            ("run:rows:y10",),
                            f"Implied PP&E useful life {life:.1f}y is outside [1.5y, 60y]",
                        )
                    )
    sum_capex = sum(float(r.get("capex") or 0.0) for r in rows)
    sum_da = sum(float(r.get(da_key) or 0.0) for r in rows)
    if sum_da > 0 and len(rows) >= 2 and float(rows[-2].get("revenue") or 0.0) > 0:
        g10 = float(rows[-1]["revenue"]) / float(rows[-2]["revenue"]) - 1.0
        if (sum_capex / sum_da) > 4.0 and g10 < 0.20:
            findings.append(
                Finding(
                    "R3",
                    "escalate",
                    ("run:rows:y10",),
                    f"10Y cumulative CapEx/D&A is {sum_capex / sum_da:.1f}x (> 4x) with Year-10 growth {g10:.1%}",
                )
            )

    # R4: Sales-to-Capital efficiency
    rev0 = (
        float(inputs["open:revenue_m"])
        if is_number(inputs.get("open:revenue_m"))
        else (
            sum(
                float(inputs[f"seg:{s}:base"])
                for s in dcf.segments(inputs)
                if is_number(inputs.get(f"seg:{s}:base"))
            )
            if engine == "fcff" and dcf.segments(inputs)
            else float(rows[0].get("revenue") or 0.0)
        )
    )
    rev10 = float(rows[-1].get("revenue") or 0.0)
    delta_sales = rev10 - rev0
    sum_rev = sum(float(r.get("revenue") or 0.0) for r in rows)
    if engine in dcf_drivers.ENGINES:
        cum_reinv = sum(
            float(r.get("capex") or 0.0)
            - float(r.get("depreciation") or 0.0)
            - float(r.get("working_capital") or 0.0)
            for r in rows
        )
    else:
        nwc = float(inputs.get("nwc_pct", dcf.NWC_PCT))
        cum_reinv = sum_capex - sum_da + max(delta_sales, 0.0) * nwc
    # Only fcff bundles intangible amortization inside da_ratio; driver:* depreciation is already
    # pure tangible PP&E depreciation (never subtract intangible amortization twice).
    amort_ratio = (
        _intangible_amort_ratio(store, ticker, rep_ccy, as_of) if engine == "fcff" else 0.0
    )
    da_ratio_eff = (sum_da / sum_rev) if sum_rev > 0 else 0.0
    # Cap credited amortization at 85% of modeled da_ratio so an amortization spike or already
    # tangible-only da_ratio never blindly zeroes out PP&E depreciation.
    credited_amort = min(amort_ratio, 0.85 * da_ratio_eff) if amort_ratio > 0 else 0.0
    tangible_da_ratio = max(0.0, da_ratio_eff - credited_amort)
    tangible_reinv = cum_reinv + sum_rev * credited_amort
    asset_light_engine = (
        engine in ("driver:acv", "driver:take_rate")
        or (sum_rev > 0 and tangible_da_ratio < 0.03 and (sum_capex / sum_rev) < 0.04)
        or (credited_amort > 0 and cum_reinv <= 0.0 < tangible_reinv)
    )
    uses_exit_mult = str(inputs.get("terminal_method") or "").strip().lower() == "exit multiple"
    if not asset_light_engine:
        if rev0 > 0 and (rev10 / rev0 - 1.0) > 0.50 and cum_reinv <= 0.0:
            findings.append(
                Finding(
                    "R4",
                    "flag" if uses_exit_mult else "escalate",
                    ("run:rows:y10",),
                    f"Capital-intensive firm grows revenue {(rev10 / rev0 - 1.0):.0%} over 10Y with non-positive net reinvestment",
                )
            )
        elif cum_reinv > 0 and delta_sales > 0:
            s2c = delta_sales / cum_reinv
            if s2c < 0.15 or s2c > 12.0:
                findings.append(
                    Finding(
                        "R4",
                        "escalate",
                        ("run:rows:y10",),
                        f"Incremental Sales-to-Capital ratio {s2c:.2f}x is outside [0.15x, 12.0x]",
                    )
                )
    elif cum_reinv > 0 and delta_sales > 0:
        s2c = delta_sales / cum_reinv
        if s2c < 0.5 or s2c > 25.0:
            findings.append(
                Finding(
                    "R4",
                    "flag",
                    ("run:rows:y10",),
                    f"Asset-light incremental Sales-to-Capital ratio {s2c:.2f}x is outside [0.5x, 25.0x]",
                )
            )

    # R5: Working capital non-negativity
    for acct in ("receivables", "inventory", "payables", "deferred_revenue"):
        open_v = inputs.get(f"open:{acct}_m")
        if is_number(open_v) and float(open_v) < -1e-6:
            findings.append(
                Finding(
                    "R5",
                    "block",
                    (f"run:inputs:open:{acct}_m",),
                    f"Opening {acct} ({float(open_v):,.1f}m) cannot be negative",
                )
            )
        pct_v = inputs.get(f"{acct}_pct")
        if is_number(pct_v) and float(pct_v) < -1e-6:
            findings.append(
                Finding(
                    "R5",
                    "block",
                    (f"run:inputs:{acct}_pct",),
                    f"{acct}_pct ({float(pct_v):.2%}) cannot be negative",
                )
            )
        for yr in range(1, 11):
            yr_v = inputs.get(f"{acct}_pct:{yr}")
            if is_number(yr_v) and float(yr_v) < -1e-6:
                findings.append(
                    Finding(
                        "R5",
                        "block",
                        (f"run:inputs:{acct}_pct:{yr}",),
                        f"{acct}_pct:{yr} ({float(yr_v):.2%}) cannot be negative",
                    )
                )
                break
        for idx, r in enumerate(rows):
            rv = r.get(acct)
            if is_number(rv) and float(rv) < -1e-6:
                findings.append(
                    Finding(
                        "R5",
                        "block",
                        (f"run:rows:y{idx + 1}",),
                        f"Balance-sheet {acct} turns negative ({float(rv):,.1f}m) in year {idx + 1}",
                    )
                )
                break
    if engine in dcf_drivers.ENGINES and not _has_negative_opening_wc(inputs):
        sum_wc = sum(float(r.get("working_capital") or 0.0) for r in rows)
        sum_ebitda = sum(float(r.get("ebitda") or 0.0) for r in rows)
        if sum_ebitda > 0 and sum_wc > 0.25 * sum_ebitda:
            findings.append(
                Finding(
                    "R5",
                    "escalate",
                    ("run:rows:y10",),
                    f"10Y working-capital inflow ({sum_wc:,.1f}m) exceeds 25% of 10Y EBITDA ({sum_ebitda:,.1f}m)",
                )
            )

    # R6: Buyback solvency constraint
    if engine in dcf_drivers.ENGINES and len(rows) >= 2:
        for idx in range(1, len(rows)):
            prev_sh = rows[idx - 1].get("shares")
            cur_sh = rows[idx].get("shares")
            cur_cash = rows[idx].get("cash")
            cur_fcf = rows[idx].get("owner_fcf")
            if (
                is_number(prev_sh)
                and is_number(cur_sh)
                and float(cur_sh) < float(prev_sh) - 1e-6
                and (
                    (is_number(cur_cash) and float(cur_cash) < -1e-6)
                    or (is_number(cur_fcf) and float(cur_fcf) < -1e-6)
                )
            ):
                findings.append(
                    Finding(
                        "R6",
                        "block",
                        (f"run:rows:y{idx + 1}",),
                        f"Share buybacks reduce share count in year {idx + 1} despite negative cash or owner FCF",
                    )
                )
                break
    return findings


def _check_discount_pillar(
    ticker: str,
    engine: str,
    inputs: Mapping[str, Any],
    outputs: Mapping[str, Any],
    store: KernelStore | None,
    rep_ccy: str,
    quote_ccy: str,
    on: str | None,
) -> list[Finding]:
    """Pillar 3 (D1-D6): US 10Y + CRP risk-free sanity, firm-vs-equity discount matching, WACC FX, CAPM, tax, ADR/FX."""
    findings: list[Finding] = []
    # D1: Risk-free rate sanity (owner convention: US 10Y Treasury + country_risk_premium;
    # honors explicit macro:10y_<ccy> only when stored) & cost-of-debt floor
    rf: float | None = None
    if is_number(inputs.get("risk_free_rate")):
        rf = float(inputs["risk_free_rate"])
        local_10y = _macro_10y(store, rep_ccy, on) if rep_ccy != "USD" else None
        us_10y = _macro_10y(store, "USD", on)
        if rf <= -0.02 or rf > 0.15:
            findings.append(
                Finding(
                    "D1",
                    "block",
                    ("run:inputs:risk_free_rate",),
                    f"risk_free_rate {rf:.2%} is outside plausible bounds (-2%, 15%]",
                )
            )
        elif local_10y is not None and abs(rf - local_10y) > 0.01 + 1e-9:
            findings.append(
                Finding(
                    "D1",
                    "block",
                    ("run:inputs:risk_free_rate",),
                    f"risk_free_rate {rf:.2%} differs from stored {rep_ccy} 10Y yield {local_10y:.2%} by > 100bp",
                )
            )
        elif local_10y is None and us_10y is not None and abs(rf - us_10y) > 0.02 + 1e-9:
            findings.append(
                Finding(
                    "D1",
                    "block",
                    ("run:inputs:risk_free_rate",),
                    f"risk_free_rate {rf:.2%} differs from stored US 10Y yield {us_10y:.2%} by > 200bp",
                )
            )
    cod = inputs.get("cost_of_debt")
    debt = float(inputs.get("total_debt_m") or 0.0)
    if is_number(cod):
        cod_f = float(cod)
        if cod_f < 0.0 or cod_f > 0.25:
            findings.append(
                Finding(
                    "D1",
                    "block",
                    ("run:inputs:cost_of_debt",),
                    f"Pre-tax cost of debt {cod_f:.2%} is outside physically plausible bounds [0%, 25%]",
                )
            )
        elif debt > 0 and (cod_f == 0.0 or (rf is not None and cod_f < rf - 0.005 - 1e-9)):
            rf_note = f"risk-free rate {rf:.2%}" if rf is not None else "market yields"
            findings.append(
                Finding(
                    "D1",
                    "flag",
                    ("run:inputs:cost_of_debt",),
                    f"Pre-tax cost of debt {cod_f:.2%} sits > 50bp below {rf_note} "
                    f"(confirm legacy fixed-rate tranches or lower-rate borrowing jurisdiction)",
                )
            )

    # D2: Firm vs. Equity discount matching
    wacc = float(outputs["wacc"]) if is_number(outputs.get("wacc")) else None
    ke_raw = outputs.get("cost_of_equity", outputs.get("ke"))
    ke = float(ke_raw) if is_number(ke_raw) else None
    if engine == "platform_fcfe" and wacc is not None and ke is None:
        findings.append(
            Finding(
                "D2",
                "block",
                ("run:outputs:wacc",),
                "platform_fcfe (equity cash flows) must discount at cost of equity (Ke), not WACC",
            )
        )
    if wacc is not None and ke is not None and wacc > ke + 1e-4:
        findings.append(
            Finding(
                "D2",
                "block",
                ("run:outputs:wacc", "run:outputs:cost_of_equity"),
                f"Discount-rate inversion: WACC ({wacc:.2%}) exceeds Cost of Equity ({ke:.2%})",
            )
        )
    if engine == "fcff":
        with contextlib.suppress(KeyError, ValueError, TypeError):
            want_ke = dcf.capm(inputs)
            if ke is not None and _apart(want_ke, ke):
                findings.append(
                    Finding(
                        "D2",
                        "block",
                        ("run:outputs:cost_of_equity",),
                        f"FCFF cost_of_equity {ke:.4%} disagrees with CAPM inputs ({want_ke:.4%})",
                    )
                )
            want_wacc = dcf.fcff_wacc(inputs)
            override = inputs.get("wacc_override")
            if is_number(override) and float(override) > 0:
                if wacc is not None and _apart(float(override), wacc):
                    findings.append(
                        Finding(
                            "D2",
                            "block",
                            ("run:outputs:wacc",),
                            f"FCFF WACC {wacc:.4%} disagrees with wacc_override {float(override):.4%}",
                        )
                    )
                elif abs(float(override) - want_wacc) > 0.005 + 1e-9:
                    findings.append(
                        Finding(
                            "D2",
                            "escalate",
                            ("run:inputs:wacc_override",),
                            f"wacc_override {float(override):.2%} drifts > 50bp from CAPM WACC {want_wacc:.2%}",
                        )
                    )
            elif wacc is not None and _apart(want_wacc, wacc):
                findings.append(
                    Finding(
                        "D2",
                        "block",
                        ("run:outputs:wacc",),
                        f"FCFF WACC {wacc:.4%} disagrees with CAPM inputs ({want_wacc:.4%})",
                    )
                )
    exit_data = outputs.get("exit")
    if isinstance(exit_data, Mapping):
        debt_m = float(inputs.get("total_debt_m") or 0.0)
        levered = debt_m > 0 and wacc is not None and ke is not None and (ke - wacc) > 0.002
        for case, horizons in cast(Mapping[str, Any], exit_data).items():
            if not isinstance(horizons, Mapping):
                continue
            for h_key, entry in cast(Mapping[str, Any], horizons).items():
                if not isinstance(entry, Mapping):
                    continue
                item = cast(Mapping[str, Any], entry)
                hb = item.get("hurdle_basis")
                hr = item.get("hurdle_rate")
                if isinstance(hb, str) and hb != "cost_of_equity":
                    findings.append(
                        Finding(
                            "D2",
                            "block",
                            (f"run:exit:{case}:{h_key}",),
                            f"Equity Exit IRR ({case} Y{h_key}) uses hurdle_basis {hb!r} instead of 'cost_of_equity'",
                        )
                    )
                elif (
                    levered and is_number(hr) and wacc is not None and abs(float(hr) - wacc) < 1e-4
                ):
                    findings.append(
                        Finding(
                            "D2",
                            "block",
                            (f"run:exit:{case}:{h_key}",),
                            f"Equity Exit IRR ({case} Y{h_key}) is benchmarked against WACC ({wacc:.2%}) instead of Ke ({ke:.2%})",
                        )
                    )

    # D3: Market-value WACC weights & currency (only 1:1 USD parity currencies exempt from fx == 1.0)
    if engine in dcf_drivers.ENGINES or engine in ("fcff", "bank_excess_return"):
        fx = inputs.get("fx_to_usd")
        usd_parity = quote_ccy == "USD" and rep_ccy in _USD_PARITY
        if (
            rep_ccy != quote_ccy
            and not usd_parity
            and is_number(fx)
            and abs(float(fx) - 1.0) < 1e-6
        ):
            findings.append(
                Finding(
                    "D3",
                    "block",
                    ("run:inputs:fx_to_usd",),
                    f"Reporting currency ({rep_ccy}) differs from quote currency ({quote_ccy}) but fx_to_usd is 1.0",
                )
            )
        if (
            engine == "fcff"
            and is_number(fx)
            and abs(float(fx) - 1.0) > 1e-4
            and "adr_ratio" not in inputs
            and wacc is not None
            and not inputs.get("wacc_override")
        ):
            with contextlib.suppress(KeyError, ValueError, TypeError):
                want_wacc = dcf.fcff_wacc(inputs)
                if _apart(want_wacc, wacc):
                    findings.append(
                        Finding(
                            "D3",
                            "block",
                            ("run:outputs:wacc",),
                            f"FCFF WACC {wacc:.4%} omitted fx_to_usd conversion on market cap (expected {want_wacc:.4%})",
                        )
                    )

    # D4: CAPM & Sovereign CRP bounds
    for bkey in ("beta", "beta_op", "beta_credit"):
        if is_number(inputs.get(bkey)):
            b = float(inputs[bkey])
            if b <= 0.0 or b > 4.0:
                findings.append(
                    Finding(
                        "D4",
                        "block",
                        (f"run:inputs:{bkey}",),
                        f"{bkey} {b:.2f} is outside (0, 4.0]",
                    )
                )
            elif b < 0.4 or b > 2.5:
                findings.append(
                    Finding(
                        "D4",
                        "escalate",
                        (f"run:inputs:{bkey}",),
                        f"{bkey} {b:.2f} is outside [0.4, 2.5]",
                    )
                )
    if is_number(inputs.get("equity_risk_premium")):
        erp = float(inputs["equity_risk_premium"])
        if erp <= 0.02 or erp > 0.10:
            findings.append(
                Finding(
                    "D4",
                    "block",
                    ("run:inputs:equity_risk_premium",),
                    f"ERP {erp:.2%} is outside (2%, 10%]",
                )
            )
        elif erp < 0.035 or erp > 0.07:
            findings.append(
                Finding(
                    "D4",
                    "escalate",
                    ("run:inputs:equity_risk_premium",),
                    f"ERP {erp:.2%} is outside [3.5%, 7%]",
                )
            )
    if is_number(inputs.get("country_risk_premium")):
        crp = float(inputs["country_risk_premium"])
        if crp < 0.0 or crp > 0.15:
            findings.append(
                Finding(
                    "D4",
                    "block",
                    ("run:inputs:country_risk_premium",),
                    f"CRP {crp:.2%} is outside [0%, 15%]",
                )
            )
        elif (
            is_number(inputs.get("risk_free_rate"))
            and float(inputs["risk_free_rate"]) > 0.08
            and crp > 0.02
        ):
            findings.append(
                Finding(
                    "D4",
                    "escalate",
                    ("run:inputs:country_risk_premium", "run:inputs:risk_free_rate"),
                    f"Possible sovereign risk double-count: local r_f {float(inputs['risk_free_rate']):.2%} plus CRP {crp:.2%}",
                )
            )

    # D5: Long-run tax & deferred tax
    cls = str(inputs.get("company_class") or "").lower()
    if cls not in ("reit", "royalty"):
        tax_key = (
            "long_run_tax_rate"
            if engine in dcf_drivers.ENGINES
            else ("tax_rate" if engine == "fcff" else "tax")
        )
        if is_number(inputs.get(tax_key)):
            tax = float(inputs[tax_key])
            if tax < 0.0 or tax >= 0.60:
                findings.append(
                    Finding(
                        "D5",
                        "block",
                        (f"run:inputs:{tax_key}",),
                        f"Long-run tax rate {tax:.1%} is outside [0%, 60%)",
                    )
                )
            elif tax < 0.10 or tax > 0.40:
                findings.append(
                    Finding(
                        "D5",
                        "escalate",
                        (f"run:inputs:{tax_key}",),
                        f"Long-run tax rate {tax:.1%} is outside [10%, 40%]",
                    )
                )
        dts10 = inputs.get("deferred_tax_share:10", inputs.get("deferred_tax_share"))
        if is_number(dts10) and float(dts10) > 0.25:
            findings.append(
                Finding(
                    "D5",
                    "escalate",
                    ("run:inputs:deferred_tax_share",),
                    f"Year-10 deferred_tax_share {float(dts10):.1%} exceeds 25%",
                )
            )

    # D6: ADR ratio & FX verification (check omitted adr_ratio defaulting to 1.0 on USD-quoted ADRs)
    want_adr = issuers.adr_ratio(ticker)
    if want_adr is not None:
        has_adr = is_number(inputs.get("adr_ratio"))
        usd_adr_engine = (
            quote_ccy == "USD"
            and rep_ccy != "USD"
            and (engine in dcf_drivers.ENGINES or engine in ("fcff", "bank_excess_return"))
        )
        if has_adr or usd_adr_engine:
            got_adr = float(inputs["adr_ratio"]) if has_adr else 1.0
            if abs(got_adr - want_adr) > 1e-4 * max(1.0, want_adr):
                findings.append(
                    Finding(
                        "D6",
                        "block",
                        ("run:inputs:adr_ratio",),
                        f"adr_ratio {got_adr:g} contradicts verified issuers.json ratio {want_adr:g}",
                    )
                )
    if (
        store is not None
        and rep_ccy != quote_ccy
        and is_number(inputs.get("fx_to_usd"))
        and float(inputs["fx_to_usd"]) > 0
    ):
        fx_lookup = market.to_currency(
            store, 1.0, rep_ccy, quote_ccy, on or dt.date.today().isoformat()
        )
        if fx_lookup is not None and fx_lookup[1] is not None and fx_lookup[0] > 0:
            drift = abs(float(inputs["fx_to_usd"]) / fx_lookup[0] - 1.0)
            if drift > 0.15:
                findings.append(
                    Finding(
                        "D6",
                        "escalate",
                        ("run:inputs:fx_to_usd",),
                        f"fx_to_usd {float(inputs['fx_to_usd']):.4f} diverges {drift:.1%} from stored FX {fx_lookup[0]:.4f}",
                    )
                )
    return findings


def _has_primary_cite(source: Mapping[str, Any], key: str) -> bool:
    for bucket in (
        cast(Mapping[str, Any], source.get("from_facts") or {}),
        cast(Mapping[str, Any], source.get("refreshed") or {}),
        cast(Mapping[str, Any], source.get("reasons") or {}),
    ):
        raw = bucket.get(key)
        if isinstance(raw, str) and _PRIMARY_CITE.search(raw):
            return True
    for entry in cast(list[dict[str, Any]], source.get("overrides") or []):
        if str(entry.get("key") or "") == key and _PRIMARY_CITE.search(
            str(entry.get("reason") or "")
        ):
            return True
    ap = cast(Mapping[str, Any], source.get("assumption_pass") or {})
    for text, named in _note_text(
        [
            source.get("note"),
            *(
                ap.get(k)
                for k in ("prose", "reasoning", "narrative", "why", "records", "review_reasons")
            ),
        ],
        target_key=key,
    ):
        if (
            named or (key == "strategic_investments_m" and _STRATEGIC.search(text))
        ) and _PRIMARY_CITE.search(text):
            return True
    return False


_SHARE_CITE_TERMS = re.compile(r"\b(?:shares?|diluted|outstanding|class\s+[ab])\b", re.I)


def _shares_to_millions(val: float, unit: str) -> float:
    u = unit.lower().strip()
    if u in {"shares_b", "billions", "billion", "b", "bn"}:
        return val * 1_000.0
    if u in {"shares_m", "millions", "million", "m", "mn"} or u.endswith("_m"):
        return val
    if u in {"shares_k", "thousands", "thousand", "k"} or u.endswith("_k"):
        return val / 1_000.0
    return val / 1e6 if abs(val) > 1e5 else val


def _is_loss_making_high_sbc(store: KernelStore, ticker: str, rep_ccy: str, as_of: str) -> bool:
    """Whether the issuer's latest admitted recent period (FY or interim, never mixing Q3 and 9M)
    has negative GAAP net income with SBC exceeding 2% of revenue (anti-dilution trap)."""
    try:
        as_of_d = dt.date.fromisoformat(as_of[:10])
    except ValueError:
        return False
    rows = [
        f
        for f in facts.get(
            store,
            ticker,
            ["fin:net_income", "fin:stock_based_compensation", "fin:revenue"],
            as_of=as_of,
        ).facts
        if f.dims == "{}"
        and f.value is not None
        and f.period_end <= as_of
        and (not f.currency or f.currency.upper() == rep_ccy)
    ]
    by_period: dict[tuple[str, str], dict[str, float]] = {}
    for f in rows:
        pt = str(f.period_type or "")
        if pt not in {"FY", "9M", "6M", "H1", "H2"} and not pt.startswith("Q"):
            continue
        try:
            age = (as_of_d - dt.date.fromisoformat(f.period_end[:10])).days
        except ValueError:
            continue
        if age < 0 or age > 550:
            continue
        by_period.setdefault((f.period_end, pt), {})[f.metric_key] = dcf_history.scale_millions(f)
    complete = [
        (end, pt, d)
        for (end, pt), d in by_period.items()
        if "fin:net_income" in d
        and "fin:stock_based_compensation" in d
        and d.get("fin:revenue", 0.0) > 0
    ]
    if not complete:
        return False
    rank = {"FY": 4, "9M": 3, "6M": 2, "H2": 2, "H1": 2}
    _, _, latest = max(complete, key=lambda item: (item[0], rank.get(item[1], 1)))
    return (
        latest["fin:net_income"] < 0
        and abs(latest["fin:stock_based_compensation"]) / latest["fin:revenue"] > 0.02
    )


def _has_verified_share_cite(
    store: KernelStore,
    ticker: str,
    source: Mapping[str, Any],
    dil_val: float,
    filed_end: str | None,
    as_of: str,
    *,
    allow_passage: bool = True,
) -> bool:
    """Whether ``diluted_shares_m`` carries a verified, recent, share-specific ``[p:id]``
    cover-page/footnote cite or a recent admitted matching ``[f:id]`` share-count fact cite
    within 5% of ``dil_val``."""
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return False
    texts: list[str] = []
    for bucket in (
        cast(Mapping[str, Any], source.get("from_facts") or {}),
        cast(Mapping[str, Any], source.get("refreshed") or {}),
        cast(Mapping[str, Any], source.get("reasons") or {}),
    ):
        raw = bucket.get("diluted_shares_m")
        if isinstance(raw, str):
            texts.append(raw)
    for entry in cast(list[dict[str, Any]], source.get("overrides") or []):
        if str(entry.get("key") or "") == "diluted_shares_m":
            texts.append(str(entry.get("reason") or ""))
    joined = " ".join(texts)
    if not joined:
        return False
    ref_day = (filed_end or as_of)[:10]
    if allow_passage:
        pids = [int(m) for m in re.findall(r"\[p:(\d+)\]", joined)]
        valid_pids: set[int] = store.issuer_passage_ids(issuer_id, pids) if pids else set()
        if valid_pids:
            passages = store.passages(ids=sorted(valid_pids))
            doc_ids = sorted(
                {int(p["document_id"]) for p in passages if p["document_id"] is not None}
            )
            docs = {int(d["id"]): d for d in store.documents_by_id(doc_ids)} if doc_ids else {}
            for p in passages:
                if not _SHARE_CITE_TERMS.search(str(p["text"] or "")):
                    continue
                doc = docs.get(int(p["document_id"])) if p["document_id"] is not None else None
                d_end = str(doc["period_end"] or "")[:10] if doc is not None else ""
                if d_end and ref_day:
                    with contextlib.suppress(ValueError):
                        if (
                            abs(
                                (dt.date.fromisoformat(ref_day) - dt.date.fromisoformat(d_end)).days
                            )
                            > 365
                        ):
                            continue
                return True
    fids = [int(m) for m in re.findall(r"\[f:(\d+)\]", joined)]
    if fids:
        for row in store.resolution_rows(fids):
            if (
                row["issuer_id"] is None
                or int(row["issuer_id"]) != issuer_id
                or str(row["status"] or "") != "admitted"
                or row["value"] is None
                or "share" not in str(row["metric_key"] or "").lower()
            ):
                continue
            r_end = str(row["period_end"] or "")[:10]
            if not r_end:
                continue
            try:
                if abs((dt.date.fromisoformat(ref_day) - dt.date.fromisoformat(r_end)).days) > 180:
                    continue
            except ValueError:
                continue
            r_m = _shares_to_millions(float(row["value"]), str(row["unit"] or ""))
            if dil_val > 0 and abs(r_m / dil_val - 1.0) <= 0.05:
                return True
    return False


_STALE_CASH_DAYS = 180
_PASSAGE_CITE_INLINE = re.compile(r"\[p:(\d+)\]")


def _cash_why_primary_cites(
    store: KernelStore, ticker: str, source: Mapping[str, Any], cash_end: str
) -> list[str]:
    """Verified primary ``[p:id]`` / ``[f:id]`` citations attached to ``cash_m`` that belong
    to ``ticker`` and come from a filing strictly newer than ``cash_end``."""
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return []
    ap = cast(Mapping[str, Any], source.get("assumption_pass") or {})
    raw_cites: list[str] = []
    for text, named in _note_text([source.get("why"), ap.get("why")], target_key="cash_m"):
        if named:
            raw_cites.extend(m.group(0) for m in _PRIMARY_CITE.finditer(text))
    for bucket in (
        cast(Mapping[str, Any], source.get("from_facts") or {}),
        cast(Mapping[str, Any], source.get("refreshed") or {}),
        cast(Mapping[str, Any], source.get("reasons") or {}),
    ):
        raw = bucket.get("cash_m")
        if isinstance(raw, str):
            raw_cites.extend(m.group(0) for m in _PASSAGE_CITE_INLINE.finditer(raw))
    if not raw_cites:
        return []

    verified: list[str] = []
    pids = list(dict.fromkeys(int(c[3:-1]) for c in raw_cites if c.startswith("[p:")))
    if pids:
        valid_pids = store.issuer_passage_ids(issuer_id, pids)
        if valid_pids:
            passages = store.passages(ids=sorted(valid_pids))
            doc_ids = sorted(
                {int(p["document_id"]) for p in passages if p["document_id"] is not None}
            )
            docs = {int(d["id"]): d for d in store.documents_by_id(doc_ids)} if doc_ids else {}
            for p in passages:
                doc = docs.get(int(p["document_id"])) if p["document_id"] is not None else None
                doc_date = (
                    str(doc["period_end"] or doc["filed_at"] or "")[:10] if doc is not None else ""
                )
                if cash_end and (not doc_date or doc_date <= cash_end):
                    continue
                verified.append(f"[p:{int(p['id'])}]")

    fids = list(dict.fromkeys(int(c[3:-1]) for c in raw_cites if c.startswith("[f:")))
    if fids:
        for row in store.resolution_rows(fids):
            if (
                row["issuer_id"] is None
                or int(row["issuer_id"]) != issuer_id
                or str(row["status"] or "") != "admitted"
            ):
                continue
            r_end = str(row["period_end"] or "")[:10]
            if cash_end and (not r_end or r_end <= cash_end):
                continue
            verified.append(f"[f:{int(row['id'])}]")

    return list(dict.fromkeys(verified))


def _has_documented_override(source: Mapping[str, Any], key: str) -> bool:
    for entry in cast(list[dict[str, Any]], source.get("overrides") or []):
        if str(entry.get("key") or "") == key and str(entry.get("reason") or "").strip():
            return True
    return False


def _check_capital_pillar(
    ticker: str,
    engine: str,
    inputs: Mapping[str, Any],
    outputs: Mapping[str, Any],
    source: Mapping[str, Any],
    store: KernelStore | None,
    rep_ccy: str,
    as_of: str,
) -> list[Finding]:
    """Pillar 4 (K1-K6): debt/leases, SBC consistency, shares/anti-dilution, strategic provenance, NCI/pref, R&D."""
    findings: list[Finding] = []
    ev = abs(float(outputs.get("operating_value_m") or 0.0))
    eq_val = outputs.get("equity_value_m")
    rows = cast(list[dict[str, Any]], outputs.get("rows") or [])

    # K4 (pure part): strategic investments ignored by fcff or missing primary filing provenance
    strategic = float(inputs.get("strategic_investments_m") or 0.0)
    if engine == "fcff" and strategic > 0:
        findings.append(
            Finding(
                "K4",
                "block",
                ("run:inputs:strategic_investments_m",),
                f"strategic_investments_m ({strategic:,.1f}m) is set on an fcff run, which ignores it in the equity bridge",
            )
        )
    elif strategic > 0 and is_number(eq_val) and float(eq_val) > 0:
        share = strategic / float(eq_val)
        if share > 0.02 and not _has_primary_cite(source, "strategic_investments_m"):
            sev = "block" if share > 0.10 else "escalate"
            findings.append(
                Finding(
                    "K4",
                    sev,
                    ("run:inputs:strategic_investments_m",),
                    f"Strategic investments ({strategic:,.1f}m, {share:.1%} of equity) lack primary [f:id]/[p:id] filing provenance",
                )
            )

    # K3 (pure part): diluted < basic & anti-dilution trap
    diluted = inputs.get("diluted_shares_m")
    basic = inputs.get("basic_shares_m")
    if is_number(diluted) and is_number(basic):
        if float(diluted) < float(basic) - 1e-6:
            findings.append(
                Finding(
                    "K3",
                    "block",
                    ("run:inputs:diluted_shares_m", "run:inputs:basic_shares_m"),
                    f"diluted_shares_m ({float(diluted):,.2f}m) is below basic_shares_m ({float(basic):,.2f}m)",
                )
            )
        elif abs(float(diluted) - float(basic)) <= 1e-4 * max(1.0, float(diluted)) and rows:
            y1_ebit = float(rows[0].get("ebit") or 0.0)
            y1_rev = float(rows[0].get("revenue") or 0.0)
            y1_sbc = float(rows[0].get("sbc") or 0.0)
            if y1_ebit < 0 and y1_rev > 0 and (y1_sbc / y1_rev) > 0.02:
                findings.append(
                    Finding(
                        "K3",
                        "flag",
                        ("run:inputs:diluted_shares_m",),
                        "GAAP loss anti-dilution trap: diluted_shares_m equals basic_shares_m despite SBC > 2% of revenue",
                    )
                )

    if store is None:
        return findings

    # Store-backed K1, K2, K3 (filing drift), K4 (cash > 105% filing), K5, K6
    bridge: dict[str, Any] = {}
    with contextlib.suppress(KeyError, ValueError, TypeError, dcf.DcfError):
        bridge = dcf.balance_sheet_bridge(store, ticker, as_of)

    # K1: Debt & IFRS 16 / ASC 842 lease matching
    filed_debt = bridge.get("total_debt_m")
    if (
        is_number(inputs.get("total_debt_m"))
        and is_number(filed_debt)
        and float(filed_debt) > 0
        and not _has_documented_override(source, "total_debt_m")
        and not _has_credit_sleeve(engine, inputs)
    ):
        model_debt = float(inputs["total_debt_m"])
        shortfall = float(filed_debt) - model_debt
        if shortfall > 0.10 * float(filed_debt) and (ev <= 0 or shortfall > 0.02 * ev):
            findings.append(
                Finding(
                    "K1",
                    "block",
                    ("run:inputs:total_debt_m",),
                    f"total_debt_m ({model_debt:,.1f}m) omits {shortfall:,.1f}m ({shortfall / float(filed_debt):.1%}) of filing debt ({float(filed_debt):,.1f}m)",
                )
            )

    def _lease_total_m() -> float:
        op_keys = [
            "fin:operating_lease_liability",
            "fin:operating_lease_liability_current",
            "fin:operating_lease_liability_non_current",
        ]
        l_facts = [
            f
            for f in facts.get(store, ticker, op_keys, as_of=as_of).facts
            if f.dims == "{}"
            and f.value is not None
            and f.period_end <= as_of
            and (not f.currency or f.currency.upper() == rep_ccy)
        ]
        if not l_facts:
            return 0.0
        latest_le = max(f.period_end for f in l_facts)
        at_le = {
            f.metric_key: abs(dcf_history.scale_millions(f))
            for f in l_facts
            if f.period_end == latest_le
        }
        if "fin:operating_lease_liability" in at_le:
            return at_le["fin:operating_lease_liability"]
        return at_le.get("fin:operating_lease_liability_current", 0.0) + at_le.get(
            "fin:operating_lease_liability_non_current", 0.0
        )

    if engine in ("fcff", "onon_economic_fcff", *dcf_drivers.ENGINES):
        with contextlib.suppress(KeyError, ValueError, TypeError, dcf.DcfError):
            lease_msg = source.get("lease_check") or dcf.lease_check(
                store, ticker, engine, inputs, as_of
            )
            if lease_msg:
                # Materiality guard: > max($10M, 2% EV)
                lease_m = _lease_total_m()
                if lease_m == 0.0 or lease_m > max(10.0, 0.02 * ev):
                    findings.append(
                        Finding("K1", "escalate", ("run:inputs:total_debt_m",), str(lease_msg))
                    )
        # IFRS 16 operating lease omission check
        if bridge.get("lease_basis") == "in_debt" and is_number(inputs.get("total_debt_m")):
            lease_m = _lease_total_m()
            if (
                lease_m > max(10.0, 0.02 * ev)
                and source.get("lease_basis") != "in_debt"
                and is_number(filed_debt)
                and float(inputs["total_debt_m"]) <= float(filed_debt) - 0.5 * lease_m
            ):
                findings.append(
                    Finding(
                        "K1",
                        "escalate",
                        ("run:inputs:total_debt_m",),
                        f"IFRS 16 operating leases ({lease_m:,.1f}m) appear omitted from total_debt_m",
                    )
                )

    # K4 (store part): cash_m > 105% of canonical liquid cash ceiling (shared helper)
    liq_ceiling, _ = dcf.effective_liquid_cash(bridge, inputs, source)
    if (
        is_number(inputs.get("cash_m"))
        and is_number(liq_ceiling)
        and float(liq_ceiling) > 0
        and not _has_documented_override(source, "cash_m")
        and float(inputs["cash_m"]) > 1.05 * float(liq_ceiling)
    ):
        ref_date = dcf.run_balance_date(inputs, source, fallback=as_of)
        cash_end = str(bridge.get("period_end") or "")[:10]
        cash_lag_days: int | None = None
        if ref_date is not None and cash_end:
            with contextlib.suppress(ValueError):
                cash_lag_days = (ref_date - dt.date.fromisoformat(cash_end)).days
        why_cites = _cash_why_primary_cites(store, ticker, source, cash_end)
        if cash_lag_days is not None and cash_lag_days > _STALE_CASH_DAYS and why_cites:
            assert ref_date is not None
            findings.append(
                Finding(
                    "K4",
                    "flag",
                    ("run:inputs:cash_m",),
                    f"cash_m ({float(inputs['cash_m']):,.1f}m) exceeds 105% of stale filing liquid "
                    f"cash & marketable securities ({float(liq_ceiling):,.1f}m as of {cash_end}, "
                    f"{cash_lag_days} days older than balance_date {ref_date.isoformat()}); "
                    f"verified against cited passage ({', '.join(why_cites)})",
                )
            )
        else:
            findings.append(
                Finding(
                    "K4",
                    "escalate",
                    ("run:inputs:cash_m",),
                    f"cash_m ({float(inputs['cash_m']):,.1f}m) exceeds 105% of filing liquid cash & "
                    f"marketable securities ({float(liq_ceiling):,.1f}m)",
                )
            )

    # K2: SBC economic expense consistency
    with contextlib.suppress(KeyError, ValueError, TypeError, dcf.DcfError):
        gaap_m, sbc_m = dcf.sbc_basis(store, ticker, as_of)
        if engine == "fcff" and gaap_m is not None and is_number(inputs.get("near_op_margin")):
            margin = float(inputs["near_op_margin"])
            if inputs.get("margin_basis") == "gaap":
                if sbc_m is not None and dcf.charges_no_sbc(
                    margin, gaap_m.value, min(1.0, abs(sbc_m.value))
                ):
                    findings.append(
                        Finding(
                            "K2",
                            "block",
                            ("run:inputs:near_op_margin",),
                            f"FCFF margin_basis='gaap' near_op_margin ({margin:.1%}) omits SBC "
                            f"(GAAP {gaap_m.value:.1%}, SBC {abs(sbc_m.value):.1%})",
                        )
                    )
            else:
                rate = float(inputs.get("near_sbc_pct") or 0.0)
                if dcf.charges_sbc_twice(margin, gaap_m.value, rate):
                    findings.append(
                        Finding(
                            "K2",
                            "block",
                            ("run:inputs:near_op_margin", "run:inputs:near_sbc_pct"),
                            f"FCFF near_op_margin ({margin:.1%}) double-charges SBC "
                            f"(GAAP {gaap_m.value:.1%}, near_sbc_pct {rate:.1%})",
                        )
                    )
        elif engine in dcf_drivers.ENGINES and sbc_m is not None and rows:
            rep_sbc = abs(sbc_m.value)
            y1_rev = float(rows[0].get("revenue") or 0.0)
            y1_sbc = float(rows[0].get("sbc") or 0.0)
            if rep_sbc > 0.02 and y1_rev > 0 and (y1_sbc / y1_rev) < 0.25 * rep_sbc:
                findings.append(
                    Finding(
                        "K2",
                        "escalate",
                        ("run:rows:y1",),
                        f"Driver Y1 SBC ({y1_sbc / y1_rev:.1%} of rev) collapses > 75% vs reported {rep_sbc:.1%}",
                    )
                )

    # K3 (store part): filing share count drift
    filed_sh = bridge.get("diluted_shares_m")
    if (
        is_number(diluted)
        and is_number(filed_sh)
        and float(filed_sh) > 0
        and not _has_documented_override(source, "diluted_shares_m")
    ):
        drift = abs(float(diluted) / float(filed_sh) - 1.0)
        upward = float(diluted) > float(filed_sh)
        if drift > 0.05:
            loss_antidilute = upward and _is_loss_making_high_sbc(store, ticker, rep_ccy, as_of)
            # Basic/single-class cover-page fallback (no diluted shares in facts): cap un-cited
            # upward drift at <= 15% (multi-class/RSU dilution); larger jumps still need a cite.
            basic_only_filing = (
                upward
                and drift <= 0.15
                and bridge.get("shares_metric") == "fin:common_shares_outstanding"
            )
            antidil_sh = bridge.get("antidilutive_excluded_shares_m")
            antidil_backed = (
                upward
                and is_number(antidil_sh)
                and float(antidil_sh) > 0
                and float(diluted) <= float(filed_sh) + float(antidil_sh) * 1.05
            )
            # Convertible tranche dilution bounded by economic materiality (convertible debt /
            # filed market cap in reporting currency): tiny notes cannot clear arbitrary inflation.
            conv_m = bridge.get("convertible_debt_m")
            conv_backed = False
            if (
                upward
                and is_number(conv_m)
                and float(conv_m) > 0
                and is_number(inputs.get("price"))
            ):
                traded = float(inputs.get("adr_ratio") or 1.0) * float(
                    inputs.get("fx_to_usd") or 1.0
                )
                mcap_rep = (float(inputs["price"]) * float(filed_sh)) / (
                    traded if traded > 0 else 1.0
                )
                if mcap_rep > 0:
                    conv_ratio = float(conv_m) / mcap_rep
                    conv_backed = conv_ratio >= 0.01 and drift <= min(0.35, conv_ratio * 1.15)
            cited_shares = upward and _has_verified_share_cite(
                store,
                ticker,
                source,
                float(diluted),
                str(bridge.get("period_end")) if bridge.get("period_end") else None,
                as_of,
                allow_passage=(drift <= 0.25),
            )
            if (
                upward
                and drift <= 0.35
                and (
                    loss_antidilute
                    or basic_only_filing
                    or antidil_backed
                    or conv_backed
                    or cited_shares
                )
            ):
                why = (
                    "GAAP loss anti-dilution trap (net income < 0, SBC > 2%)"
                    if loss_antidilute
                    else "filing facts hold basic/single-class shares only (multi-class/RSU full dilution)"
                    if basic_only_filing
                    else "within filing anti-dilutive excluded share tranche"
                    if antidil_backed
                    else "convertible debt tranche dilution on file"
                    if conv_backed
                    else "verified primary cover-page/share-count cite"
                )
                findings.append(
                    Finding(
                        "K3",
                        "flag",
                        ("run:inputs:diluted_shares_m",),
                        f"diluted_shares_m ({float(diluted):,.2f}m) exceeds filing "
                        f"({float(filed_sh):,.2f}m) by {drift:.1%} ({why})",
                    )
                )
            elif drift > 0.25:
                findings.append(
                    Finding(
                        "K3",
                        "block",
                        ("run:inputs:diluted_shares_m",),
                        f"diluted_shares_m ({float(diluted):,.2f}m) diverges {drift:.1%} (> 25%) from latest filing ({float(filed_sh):,.2f}m)",
                    )
                )
            else:
                findings.append(
                    Finding(
                        "K3",
                        "escalate",
                        ("run:inputs:diluted_shares_m",),
                        f"diluted_shares_m ({float(diluted):,.2f}m) drifts {drift:.1%} from latest filing ({float(filed_sh):,.2f}m)",
                    )
                )

    # K5: Minority interest & preferred stock
    if ev > 0:
        nci_keys = [
            "fin:noncontrolling_interest",
            "fin:minority_interest",
            "fin:redeemable_noncontrolling_interest",
            "fin:preferred_stock",
            "fin:preferred_stock_value",
        ]
        k5_facts = [
            f
            for f in facts.get(store, ticker, nci_keys, as_of=as_of).facts
            if f.dims == "{}"
            and f.value is not None
            and f.period_end <= as_of
            and (not f.currency or f.currency.upper() == rep_ccy)
        ]
        if k5_facts:
            latest_end = max(f.period_end for f in k5_facts)
            at_end = {
                f.metric_key: dcf_history.scale_millions(f)
                for f in k5_facts
                if f.period_end == latest_end
            }
            nci_m = max(
                0.0,
                at_end.get("fin:noncontrolling_interest", at_end.get("fin:minority_interest", 0.0)),
            ) + max(0.0, at_end.get("fin:redeemable_noncontrolling_interest", 0.0))
            pref_m = max(
                0.0, at_end.get("fin:preferred_stock", at_end.get("fin:preferred_stock_value", 0.0))
            )
            modeled = (
                float(inputs.get("minority_interest_m") or 0.0)
                + float(inputs.get("preferred_stock_m") or 0.0)
                + float(inputs.get("corp_preferred") or 0.0)
            )
            debt_buf = (
                max(0.0, float(inputs.get("total_debt_m") or 0.0) - float(filed_debt))
                if is_number(filed_debt)
                else 0.0
            )
            omitted = max(0.0, (nci_m + pref_m) - modeled - debt_buf)
            if omitted / ev > 0.10:
                findings.append(
                    Finding(
                        "K5",
                        "block",
                        ("run:outputs:equity_value_m",),
                        f"Omitted minority interest & preferred stock ({omitted:,.1f}m) exceeds 10% of EV ({ev:,.1f}m)",
                    )
                )
            elif omitted / ev > 0.02:
                findings.append(
                    Finding(
                        "K5",
                        "escalate",
                        ("run:outputs:equity_value_m",),
                        f"Omitted minority interest & preferred stock ({omitted:,.1f}m) is {omitted / ev:.1%} of EV",
                    )
                )

    # K6: R&D expense vs. capitalization
    if engine in dcf_drivers.ENGINES and rows and not inputs.get("capitalize_rd"):
        y1_rd_rate = inputs.get("base:research_development:y1")
        if is_number(y1_rd_rate):
            rd_facts = [
                f
                for f in facts.get(
                    store, ticker, ["fin:research_and_development", "fin:revenue"], as_of=as_of
                ).facts
                if f.dims == "{}"
                and f.value is not None
                and f.period_type == "FY"
                and f.period_end <= as_of
                and (not f.currency or f.currency.upper() == rep_ccy)
            ]
            by_end: dict[str, dict[str, float]] = {}
            for f in rd_facts:
                by_end.setdefault(f.period_end, {})[f.metric_key] = abs(
                    dcf_history.scale_millions(f)
                )
            pairs = [
                (end, d["fin:research_and_development"] / d["fin:revenue"])
                for end, d in by_end.items()
                if "fin:research_and_development" in d and d.get("fin:revenue", 0.0) > 0
            ]
            if pairs:
                _, hist_rd = max(pairs, key=lambda pair: pair[0])
                if hist_rd > 0.03 and float(y1_rd_rate) < 0.25 * hist_rd:
                    findings.append(
                        Finding(
                            "K6",
                            "block",
                            ("run:inputs:base:research_development:y1",),
                            f"Year-1 R&D ({float(y1_rd_rate):.1%}) drops > 75% vs historical {hist_rd:.1%} without capitalization flag",
                        )
                    )
    return findings


def _quarterly_facts(
    store: KernelStore, ticker: str, metric_key: str, rep_ccy: str, as_of: str
) -> list[facts.ResolvedFact]:
    return sorted(
        (
            f
            for f in facts.get(store, ticker, [metric_key], as_of=as_of).facts
            if f.dims == "{}"
            and f.period_end <= as_of
            and f.period_type
            and f.period_type.startswith("Q")
            and f.value is not None
            and (not f.currency or f.currency.upper() == rep_ccy)
        ),
        key=lambda f: f.period_end,
    )


def _check_near_term_pillar(
    ticker: str,
    engine: str,
    inputs: Mapping[str, Any],
    outputs: Mapping[str, Any],
    scenarios: Mapping[str, Any],
    detail: Mapping[str, Any],
    store: KernelStore | None,
    rep_ccy: str,
    quote_ccy: str,
    as_of: str,
) -> list[Finding]:
    """Pillar 5 (N1-N5): implied Q4 plausibility, immutable YTD, scenario monotonicity, 3P scale, anchor freshness."""
    findings: list[Finding] = []
    rows = cast(list[dict[str, Any]], outputs.get("rows") or [])

    # N3: Full scenario monotonicity (all engines: FV, exit multiples, Exit IRRs, implied_g, P/E)
    fv_vals = [_scenario_value(scenarios, c) for c in _CASES]
    if all(v is not None for v in fv_vals):
        b_fv, base_fv, u_fv = (cast(float, v) for v in fv_vals)
        if not (b_fv <= base_fv + 1e-6 and base_fv <= u_fv + 1e-6):
            findings.append(
                Finding(
                    "N3",
                    "block",
                    ("run:scenarios",),
                    f"Fair value monotonicity violated: bear {b_fv:.2f}, base {base_fv:.2f}, bull {u_fv:.2f}",
                )
            )
    if isinstance(outputs.get("exit"), Mapping):
        for h in ("5", "10"):
            e_bear = _exit_entry(outputs, "bear", h)
            e_base = _exit_entry(outputs, "base", h)
            e_bull = _exit_entry(outputs, "bull", h)
            mults = [e.get("exit_multiple") for e in (e_bear, e_base, e_bull)]
            if is_number(mults[0]) and is_number(mults[1]) and is_number(mults[2]):
                mb, m0, mu = float(mults[0]), float(mults[1]), float(mults[2])
                if not (mb <= m0 + 1e-6 and m0 <= mu + 1e-6):
                    # Cyclical trough exemption: bear EBITDA margin < 0.5x base -> escalate
                    trough = False
                    if mb > m0:
                        b_rows = _case_rows(engine, inputs, outputs, scenarios, "bear")
                        idx = int(h) - 1
                        if len(b_rows) > idx and len(rows) > idx:
                            br, r0 = b_rows[idx], rows[idx]
                            bm = (
                                float(
                                    br.get(
                                        "ebitda",
                                        float(br.get("ebit") or 0.0) + float(br.get("da") or 0.0),
                                    )
                                )
                                / float(br["revenue"])
                                if float(br.get("revenue") or 0.0) > 0
                                else None
                            )
                            m_base = (
                                float(
                                    r0.get(
                                        "ebitda",
                                        float(r0.get("ebit") or 0.0) + float(r0.get("da") or 0.0),
                                    )
                                )
                                / float(r0["revenue"])
                                if float(r0.get("revenue") or 0.0) > 0
                                else None
                            )
                            if (
                                bm is not None
                                and m_base is not None
                                and m_base > 0
                                and bm < 0.5 * m_base
                            ):
                                trough = True
                    findings.append(
                        Finding(
                            "N3",
                            "escalate" if trough else "block",
                            (f"run:exit:bear:{h}", f"run:exit:base:{h}", f"run:exit:bull:{h}"),
                            f"Year-{h} exit multiples out of order: bear {mb:g}x, base {m0:g}x, bull {mu:g}x",
                        )
                    )
            irrs = [e.get("irr") for e in (e_bear, e_base, e_bull)]
            if is_number(irrs[0]) and is_number(irrs[1]) and is_number(irrs[2]):
                ib, i0, iu = float(irrs[0]), float(irrs[1]), float(irrs[2])
                if not (ib <= i0 + 1e-5 and i0 <= iu + 1e-5):
                    findings.append(
                        Finding(
                            "N3",
                            "block",
                            (f"run:exit:bear:{h}", f"run:exit:base:{h}", f"run:exit:bull:{h}"),
                            f"Year-{h} Exit IRRs out of order: bear {ib:.2%}, base {i0:.2%}, bull {iu:.2%}",
                        )
                    )
            igs = [e.get("implied_g") for e in (e_bear, e_base, e_bull)]
            if (
                is_number(igs[0])
                and is_number(igs[1])
                and float(igs[0]) > float(igs[1]) + dcf_terminal.BEAR_IMPLIED_G_TOLERANCE
            ):
                findings.append(
                    Finding(
                        "N3",
                        "escalate",
                        (f"run:exit:bear:{h}", f"run:exit:base:{h}"),
                        f"Year-{h} bear implied_g ({float(igs[0]):.2%}) exceeds base ({float(igs[1]):.2%})",
                    )
                )
            elif (
                is_number(igs[1])
                and is_number(igs[2])
                and float(igs[1]) > float(igs[2]) + dcf_terminal.BEAR_IMPLIED_G_TOLERANCE
            ):
                findings.append(
                    Finding(
                        "N3",
                        "escalate",
                        (f"run:exit:base:{h}", f"run:exit:bull:{h}"),
                        f"Year-{h} base implied_g ({float(igs[1]):.2%}) exceeds bull ({float(igs[2]):.2%})",
                    )
                )
            b_pe, base_pe = e_bear.get("implied_exit_pe"), e_base.get("implied_exit_pe")
            if (
                is_number(b_pe)
                and is_number(base_pe)
                and float(base_pe) > 0
                and float(b_pe) > 1.5 * float(base_pe)
            ):
                findings.append(
                    Finding(
                        "N3",
                        "flag",
                        (f"run:exit:bear:{h}", f"run:exit:base:{h}"),
                        f"Year-{h} bear exit P/E ({float(b_pe):.1f}x) exceeds 1.5x base P/E ({float(base_pe):.1f}x)",
                    )
                )

    # N4: Damodaran 3P Test (scale-aware USD revenue ceiling, CAGR, dimensionless margin ceiling)
    if rows and engine in (
        *dcf_drivers.ENGINES,
        "fcff",
        "meli_sotp",
        "platform_fcfe",
        "onon_economic_fcff",
    ):
        to_usd: float | None
        if rep_ccy == "USD":
            to_usd = 1.0
        elif (
            engine == "onon_economic_fcff"
            and is_number(inputs.get("chf_per_usd"))
            and float(inputs["chf_per_usd"]) > 0
        ):
            to_usd = 1.0 / float(inputs["chf_per_usd"])
        elif (
            quote_ccy == "USD"
            and is_number(inputs.get("fx_to_usd"))
            and float(inputs["fx_to_usd"]) > 0
        ):
            to_usd = float(inputs["fx_to_usd"])
        elif store is not None:
            fx_usd = market.to_currency(store, 1.0, rep_ccy, "USD", as_of)
            to_usd = fx_usd[0] if (fx_usd is not None and fx_usd[0] > 0) else None
        else:
            to_usd = None
        rev_key = "operating_revenue" if engine == "meli_sotp" else "revenue"
        if to_usd is not None:
            rev1 = float(rows[0].get(rev_key) or 0.0) * to_usd
            rev10 = float(rows[-1].get(rev_key) or 0.0) * to_usd
            if rev10 > max(3_000_000.0, 5.0 * rev1):
                findings.append(
                    Finding(
                        "N4",
                        "block",
                        ("run:rows:y10",),
                        f"Year-10 revenue (${rev10 / 1e6:.2f}T USD) breaches scale-aware 3P ceiling",
                    )
                )
            elif rev10 > max(1_500_000.0, 3.0 * rev1):
                findings.append(
                    Finding(
                        "N4",
                        "escalate",
                        ("run:rows:y10",),
                        f"Year-10 revenue (${rev10 / 1e6:.2f}T USD) exceeds scale-aware 3P ceiling",
                    )
                )
            if rev1 > 0 and rev10 > 0 and len(rows) >= 2:
                cagr = (rev10 / rev1) ** (1.0 / (len(rows) - 1)) - 1.0
                if (rev1 > 50_000.0 and cagr > 0.20) or (rev1 > 10_000.0 and cagr > 0.28):
                    findings.append(
                        Finding(
                            "N4",
                            "escalate",
                            ("run:rows:y10",),
                            f"Scale-conditioned 10Y revenue CAGR {cagr:.1%} exceeds base-rate ceiling on ${rev1 / 1e3:,.1f}B starting scale",
                        )
                    )
        cls = str(inputs.get("company_class") or "").lower()
        bm = str(inputs.get("business_model") or "").lower()
        if cls != "royalty" and bm != "royalty":
            ebit_key = "operating_ebit" if engine == "meli_sotp" else "ebit"
            tail = rows[4:] if len(rows) >= 5 else rows
            margins = [
                float(r.get(ebit_key) or 0.0) / float(r[rev_key])
                for r in tail
                if float(r.get(rev_key) or 0.0) > 0 and is_number(r.get(ebit_key))
            ]
            if margins:
                max_m = max(margins)
                if max_m > 0.85:
                    findings.append(
                        Finding(
                            "N4",
                            "block",
                            ("run:rows:y10",),
                            f"Non-royalty EBIT margin {max_m:.1%} exceeds 85% ceiling",
                        )
                    )
                elif max_m > 0.65:
                    findings.append(
                        Finding(
                            "N4",
                            "escalate",
                            ("run:rows:y10",),
                            f"Non-royalty EBIT margin {max_m:.1%} exceeds 65% ceiling",
                        )
                    )

    # N1 & N2 (near-term stub & YTD actuals)
    ytd_q_raw = inputs.get("ytd:quarters")
    ytd_q = round(float(ytd_q_raw)) if is_number(ytd_q_raw) else 0
    hist = cast(dict[str, Any], detail.get("history") or {})
    hist_by_key = {
        str(r.get("key") or ""): cast(dict[str, Any], r.get("cells") or {})
        for r in cast(list[dict[str, Any]], hist.get("rows") or [])
    }
    ytd_rev_val = hist_by_key.get("revenue", {}).get("ytd", {}).get("value")
    if not is_number(ytd_rev_val) and is_number(inputs.get("ytd:revenue_m")):
        ytd_rev_val = inputs["ytd:revenue_m"]
    ytd_ebit_val = hist_by_key.get("ebit", {}).get("ytd", {}).get("value")
    if not is_number(ytd_ebit_val) and is_number(inputs.get("ytd:ebit_m")):
        ytd_ebit_val = inputs["ytd:ebit_m"]

    q3_rev_m: float | None = None
    pq4_rev_m: float | None = None
    q3_ebit_m: float | None = None
    pq4_ebit_m: float | None = None
    if store is not None and is_number(inputs.get("fiscal_year_end")) and ytd_q == 3:
        first_end = dt.date.fromordinal(int(inputs["fiscal_year_end"]))

        def _in_win(end_s: str, lo: int, hi: int) -> bool:
            delta = (first_end - dt.date.fromisoformat(end_s[:10])).days
            return lo <= delta <= hi

        q_revs = _quarterly_facts(store, ticker, "fin:revenue", rep_ccy, as_of)
        q_ebits = _quarterly_facts(store, ticker, "fin:operating_income", rep_ccy, as_of)
        q3_r = [f for f in q_revs if f.period_type == "Q3" and _in_win(f.period_end, 60, 125)]
        pq4_r = [f for f in q_revs if f.period_type == "Q4" and _in_win(f.period_end, 330, 400)]
        q3_e = [f for f in q_ebits if f.period_type == "Q3" and _in_win(f.period_end, 60, 125)]
        pq4_e = [f for f in q_ebits if f.period_type == "Q4" and _in_win(f.period_end, 330, 400)]
        if q3_r:
            q3_rev_m = dcf_history.scale_millions(q3_r[-1])
        if pq4_r:
            pq4_rev_m = dcf_history.scale_millions(pq4_r[-1])
        if q3_e:
            q3_ebit_m = dcf_history.scale_millions(q3_e[-1])
        if pq4_e:
            pq4_ebit_m = dcf_history.scale_millions(pq4_e[-1])

    # N1: implied remaining-year / Q4 plausibility (skip duplicate rem_rev<=0 when fy1_stub covers it on driver:*)
    fy1_stub = outputs.get("fy1_stub") if isinstance(outputs.get("fy1_stub"), Mapping) else None
    if (
        is_number(ytd_rev_val)
        and float(ytd_rev_val) > 0
        and (engine in dcf_drivers.ENGINES or engine == "fcff")
    ):
        ytd_rev = float(ytd_rev_val)
        for case in _CASES:
            c_rows = _case_rows(engine, inputs, outputs, scenarios, case)
            if not c_rows:
                continue
            fy1_rev = float(c_rows[0].get("revenue") or 0.0)
            rem_rev = fy1_rev - ytd_rev
            s1_covered = (
                engine in dcf_drivers.ENGINES
                and fy1_stub is not None
                and isinstance(cast(Mapping[str, Any], fy1_stub).get(case), Mapping)
                and is_number(
                    cast(Mapping[str, Any], cast(Mapping[str, Any], fy1_stub)[case]).get(
                        "stub_revenue_m"
                    )
                )
                and float(
                    cast(Mapping[str, Any], cast(Mapping[str, Any], fy1_stub)[case])[
                        "stub_revenue_m"
                    ]
                )
                <= 0.0
            )
            if rem_rev <= 0.0:
                if not s1_covered:
                    findings.append(
                        Finding(
                            "N1",
                            "block",
                            (f"run:{case}:rows:y1",),
                            f"Implied remaining Year-1 revenue in {case} is non-positive ({rem_rev:,.1f}m = FY1 {fy1_rev:,.1f}m - YTD {ytd_rev:,.1f}m)",
                        )
                    )
                continue
            if (
                ytd_q == 3
                and q3_rev_m is not None
                and q3_rev_m > 0
                and pq4_rev_m is not None
                and pq4_rev_m > 0
            ):
                yoy_drop = 1.0 - rem_rev / pq4_rev_m
                qoq_drop = 1.0 - rem_rev / q3_rev_m
                if yoy_drop > 0.45 and qoq_drop > 0.45:
                    findings.append(
                        Finding(
                            "N1",
                            "block",
                            (f"run:{case}:rows:y1",),
                            f"Implied Q4 revenue in {case} ({rem_rev:,.1f}m) collapses {yoy_drop:.0%} YoY and {qoq_drop:.0%} QoQ (> 45% both)",
                        )
                    )
                elif yoy_drop > 0.28 and qoq_drop > 0.28:
                    findings.append(
                        Finding(
                            "N1",
                            "escalate",
                            (f"run:{case}:rows:y1",),
                            f"Implied Q4 revenue in {case} ({rem_rev:,.1f}m) drops {yoy_drop:.0%} YoY and {qoq_drop:.0%} QoQ (> 28% both)",
                        )
                    )
            if (
                ytd_q == 3
                and is_number(ytd_ebit_val)
                and q3_rev_m is not None
                and q3_rev_m > 0
                and pq4_rev_m is not None
                and pq4_rev_m > 0
                and q3_ebit_m is not None
                and pq4_ebit_m is not None
            ):
                rem_ebit = float(c_rows[0].get("ebit") or 0.0) - float(ytd_ebit_val)
                iq4_m = rem_ebit / rem_rev
                q3_m = q3_ebit_m / q3_rev_m
                pq4_m = pq4_ebit_m / pq4_rev_m
                if (q3_m - iq4_m) > 0.30 and (pq4_m - iq4_m) > 0.30:
                    findings.append(
                        Finding(
                            "N1",
                            "escalate",
                            (f"run:{case}:rows:y1",),
                            f"Implied Q4 EBIT margin in {case} ({iq4_m:.1%}) drops > 30pp below both Q3 ({q3_m:.1%}) and prior Q4 ({pq4_m:.1%})",
                        )
                    )

    # N2: Immutable reported YTD actuals
    if store is not None and ytd_q in (1, 2, 3) and is_number(inputs.get("fiscal_year_end")):
        first_end = dt.date.fromordinal(int(inputs["fiscal_year_end"]))
        periods = dcf_history.spans(first_end)
        this_yr = {q: periods[dcf_history.THIS_YEAR + q] for q in range(ytd_q)}
        cutoff_d = (
            dt.date.fromordinal(int(inputs["balance_date"])) + dt.timedelta(days=10)
            if is_number(inputs.get("balance_date"))
            else dt.date.fromisoformat(as_of[:10])
        )
        cutoff = min(cutoff_d.isoformat(), as_of)
        ytd_checks = (
            ("ytd:revenue_m", "fin:revenue", False),
            ("ytd:operating_cash_flow_m", "fin:net_cash_from_operating", False),
            ("ytd:capex_m", "fin:capital_expenditure", True),
            ("ytd:sbc_m", "fin:stock_based_compensation", True),
        )
        for in_key, metric_key, use_abs in ytd_checks:
            if not is_number(inputs.get(in_key)):
                continue
            if (
                in_key == "ytd:operating_cash_flow_m"
                and _has_credit_sleeve(engine, inputs)
                and is_number(inputs.get(dcf_drivers.CREDIT_CASH))
            ):
                # Credit-sleeve issuers separate credit-book funding out of OCF (checked by C1-C4).
                continue
            mf = [
                f
                for f in facts.get(store, ticker, [metric_key], as_of=as_of).facts
                if f.dims == "{}"
                and f.value is not None
                and f.period_end <= cutoff
                and (not f.currency or f.currency.upper() == rep_ccy)
            ]
            held = dcf_history.facts_by_column(mf, this_yr, balance=False)
            if len(held) == ytd_q:
                rep_tot = sum(
                    abs(dcf_history.scale_millions(held[q]))
                    if use_abs
                    else dcf_history.scale_millions(held[q])
                    for q in range(ytd_q)
                )
                mod_val = float(inputs[in_key])
                if abs(mod_val - rep_tot) > 0.01 * max(abs(rep_tot), 1.0):
                    findings.append(
                        Finding(
                            "N2",
                            "block",
                            (f"run:inputs:{in_key}",),
                            f"{in_key} ({mod_val:,.1f}m) disagrees > 1% with reported YTD facts ({rep_tot:,.1f}m)",
                        )
                    )
    if ytd_q == 3 and (engine in dcf_drivers.ENGINES or engine == "fcff"):
        bear_r = _case_rows(engine, inputs, outputs, scenarios, "bear")
        bull_r = _case_rows(engine, inputs, outputs, scenarios, "bull")
        q3_ref = q3_rev_m
        if q3_ref is None and is_number(ytd_rev_val) and float(ytd_rev_val) > 0:
            q3_ref = float(ytd_rev_val) / 3.0
        if (
            q3_ref is None
            and is_number(inputs.get("open:revenue_m"))
            and float(inputs["open:revenue_m"]) > 0
        ):
            q3_ref = float(inputs["open:revenue_m"]) / 4.0
        if bear_r and bull_r and q3_ref is not None and q3_ref > 0:
            spread = float(bull_r[0].get("revenue") or 0.0) - float(bear_r[0].get("revenue") or 0.0)
            if spread > 0.60 * q3_ref:
                findings.append(
                    Finding(
                        "N2",
                        "escalate",
                        ("run:scenarios",),
                        f"9M YTD actuals exist yet bull-bear Year-1 revenue spread ({spread:,.1f}m) exceeds 60% of Q3 revenue ({q3_ref:,.1f}m)",
                    )
                )
        if rows:
            y1_fcf = float(
                rows[0].get("owner_ufcf" if engine in dcf_drivers.ENGINES else "fcf") or 0.0
            )
            ytd_fcf: float | None = None
            if is_number(inputs.get("ytd:fcf_m")):
                ytd_fcf = float(inputs["ytd:fcf_m"])
            elif is_number(inputs.get("ytd:operating_cash_flow_m")):
                ytd_fcf = (
                    float(inputs["ytd:operating_cash_flow_m"])
                    - float(inputs.get("ytd:capex_m") or 0.0)
                    - float(inputs.get("ytd:sbc_m") or 0.0)
                )
            if ytd_fcf is not None and ytd_fcf > 0 and y1_fcf > 0:
                stub_fcf = y1_fcf - ytd_fcf
                if stub_fcf > ytd_fcf:
                    findings.append(
                        Finding(
                            "N2",
                            "flag",
                            ("run:rows:y1",),
                            f"Extreme implied Q4 stub FCF jump ({stub_fcf:,.1f}m vs 9M YTD {ytd_fcf:,.1f}m)",
                        )
                    )

    # N5: Opening anchor & balance-sheet freshness
    fy0_cell = cast(Mapping[str, Any], hist_by_key.get("revenue", {}).get("fy_0") or {})
    fy0_rev = fy0_cell.get("value")
    if is_number(fy0_rev) and float(fy0_rev) > 0 and is_number(inputs.get("open:revenue_m")):
        gap = abs(float(inputs["open:revenue_m"]) / float(fy0_rev) - 1.0)
        if gap > 0.05:
            findings.append(
                Finding(
                    "N5",
                    "block",
                    ("run:inputs:open:revenue_m", "run:history:revenue:fy_0"),
                    f"open:revenue_m ({float(inputs['open:revenue_m']):,.1f}m) diverges {gap:.1%} (> 5%) from fy_0 ({float(fy0_rev):,.1f}m)",
                )
            )
        elif gap > 0.02:
            findings.append(
                Finding(
                    "N5",
                    "flag",
                    ("run:inputs:open:revenue_m", "run:history:revenue:fy_0"),
                    f"open:revenue_m ({float(inputs['open:revenue_m']):,.1f}m) differs {gap:.1%} from fy_0 ({float(fy0_rev):,.1f}m)",
                )
            )
    if store is not None:
        bal_date: dt.date | None = None
        if is_number(inputs.get("balance_date")):
            bal_date = dt.date.fromordinal(int(inputs["balance_date"]))
        elif isinstance(
            cast(Mapping[str, Any], detail.get("source") or {}).get("balance_as_of"), str
        ):
            with contextlib.suppress(ValueError):
                bal_date = dt.date.fromisoformat(
                    str(cast(Mapping[str, Any], detail["source"])["balance_as_of"])[:10]
                )
        if bal_date is not None:
            latest_facts = [
                f.period_end
                for f in facts.get(
                    store, ticker, ["fin:revenue", "fin:cash_and_equivalents"], as_of=as_of
                ).facts
                if f.dims == "{}" and f.value is not None and f.period_end <= as_of
            ]
            if latest_facts:
                newest_d = dt.date.fromisoformat(max(latest_facts)[:10])
                stale_days = 210 if issuers.cadence(ticker) == "semiannual" else 120
                lag = (newest_d - bal_date).days
                if lag > stale_days:
                    findings.append(
                        Finding(
                            "N5",
                            "escalate",
                            ("run:inputs:balance_date",),
                            f"Balance sheet ({bal_date.isoformat()}) is {lag} days behind latest admitted filing ({newest_d.isoformat()})",
                        )
                    )
    return findings


def _check_exit_pillar(
    engine: str,
    inputs: Mapping[str, Any],
    outputs: Mapping[str, Any],
    scenarios: Mapping[str, Any],
    detail: Mapping[str, Any],
) -> list[Finding]:
    """Pillar 6 (X1-X4): KVD equivalence & P/E, Y5 vs Y10 coherence, Y5 PV vs 10Y DCF, dual-method cross-check."""
    if engine not in dcf_drivers.ENGINES and engine != "fcff":
        return []
    findings: list[Finding] = []
    rows = cast(list[dict[str, Any]], outputs.get("rows") or [])
    exit5 = _exit_entry(outputs, "base", "5")
    exit10 = _exit_entry(outputs, "base", "10")
    wacc = _discount_rate(engine, outputs)

    # X1: Exit multiple <-> KVD equivalence & Y10 exit P/E
    if not _is_gordon_primary(engine, inputs) and exit10:
        ronic = float(inputs.get("ronic", dcf_terminal.RONIC))
        ev10 = exit10.get("exit_ev_m")
        y10 = _y10_nopat_fcf_da_rev(engine, inputs, rows)
        nopat_10 = y10[0] if y10 is not None else None
        if (
            nopat_10 is not None
            and nopat_10 > 0
            and is_number(ev10)
            and float(ev10) > 0
            and wacc is not None
            and ronic > wacc
            and exit10.get("implied_g") is None
        ):
            findings.append(
                Finding(
                    "X1",
                    "block",
                    ("run:exit:base:10",),
                    "Year-10 exit multiple has no real KVD implied_g root despite RONIC > WACC",
                )
            )
        pe10 = exit10.get("implied_exit_pe")
        g10 = exit10.get("revenue_growth")
        if not is_number(g10) and len(rows) >= 2 and float(rows[-2].get("revenue") or 0.0) > 0:
            g10 = float(rows[-1]["revenue"]) / float(rows[-2]["revenue"]) - 1.0
        ebit_m10 = (
            float(rows[-1].get("ebit") or 0.0) / float(rows[-1]["revenue"])
            if rows and float(rows[-1].get("revenue") or 0.0) > 0
            else 0.1
        )
        if (
            is_number(pe10)
            and float(pe10) > 0
            and is_number(g10)
            and float(g10) < 0.15
            and ebit_m10 >= 0.03
        ):
            if float(pe10) > 80.0:
                findings.append(
                    Finding(
                        "X1",
                        "block",
                        ("run:exit:base:10",),
                        f"Year-10 implied exit P/E ({float(pe10):.1f}x) exceeds 80x on {float(g10):.1%} (< 15%) growth",
                    )
                )
            elif float(pe10) > 45.0:
                findings.append(
                    Finding(
                        "X1",
                        "escalate",
                        ("run:exit:base:10",),
                        f"Year-10 implied exit P/E ({float(pe10):.1f}x) exceeds 45x on {float(g10):.1%} (< 15%) growth",
                    )
                )

    # X2: Y5 vs Y10 lifecycle multiple coherence
    m5, m10 = exit5.get("exit_multiple"), exit10.get("exit_multiple")
    g5, g10 = exit5.get("revenue_growth"), exit10.get("revenue_growth")
    if (
        is_number(m5)
        and is_number(m10)
        and float(m5) > 0
        and float(m10) > 0
        and is_number(g5)
        and is_number(g10)
    ):
        margin_gain = 0.0
        if len(rows) >= 10:
            r5, r10 = rows[4], rows[9]
            rev5, rev10 = float(r5.get("revenue") or 0.0), float(r10.get("revenue") or 0.0)
            if rev5 > 0 and rev10 > 0:
                eb5 = float(
                    r5.get("ebitda", float(r5.get("ebit") or 0.0) + float(r5.get("da") or 0.0))
                )
                eb10 = float(
                    r10.get("ebitda", float(r10.get("ebit") or 0.0) + float(r10.get("da") or 0.0))
                )
                margin_gain = (eb10 / rev10) - (eb5 / rev5)
        if (float(g5) - float(g10)) > 0.03 and margin_gain < 0.05 and float(m10) > 1.05 * float(m5):
            findings.append(
                Finding(
                    "X2",
                    "escalate",
                    ("run:exit:base:5", "run:exit:base:10"),
                    f"Year-10 multiple ({float(m10):.1f}x) expands >5% above Year-5 ({float(m5):.1f}x) "
                    f"despite growth slowing from {float(g5):.1%} to {float(g10):.1%}",
                )
            )
        elif float(m5) > 2.0 * float(m10) and (float(g5) - float(g10)) <= 0.03:
            findings.append(
                Finding(
                    "X2",
                    "flag",
                    ("run:exit:base:5", "run:exit:base:10"),
                    f"Year-5 multiple ({float(m5):.1f}x) is >2x Year-10 ({float(m10):.1f}x) without material growth deceleration",
                )
            )

    # X3: Year-5 exit PV vs 10-Year DCF coherence across all 3 cases (upgrades W7)
    made_y5 = engine != "fcff" or (
        is_number(inputs.get("exit_multiple_y5")) and inputs.get("terminal_method") != "Perpetuity"
    )
    price = float(inputs.get("price") or 0.0)
    if made_y5:
        for case in _CASES:
            c_exit5 = _exit_entry(outputs, case, "5")
            if "implied_exit_pe" not in c_exit5:
                continue
            c_fv = (
                outputs.get("value_per_share")
                if case == "base"
                else _scenario_value(scenarios, case)
            )
            if (
                not is_number(c_fv)
                or float(c_fv) <= 0
                or (price > 0 and float(c_fv) <= 0.10 * price)
            ):
                continue
            if case == "base":
                y5_val = _year5_exit_value(engine, inputs, outputs, c_exit5)
            else:
                c_rows = _case_rows(engine, inputs, outputs, scenarios, case)
                c_out = {**outputs, "rows": c_rows}
                y5_val = _year5_exit_value(engine, inputs, c_out, c_exit5)
            if y5_val is None:
                continue
            gap = abs((y5_val - float(c_fv)) / float(c_fv))
            addr = (
                f"run:exit:{case}:5",
                "run:outputs:value_per_share" if case == "base" else "run:scenarios",
            )
            if gap > 0.50:
                findings.append(
                    Finding(
                        "X3",
                        "block",
                        addr,
                        f"{case.capitalize()} Year-5 exit PV ({y5_val:,.2f}) diverges {gap:.1%} (> 50%) from 10Y DCF ({float(c_fv):,.2f})",
                    )
                )
            elif gap > 0.25:
                findings.append(
                    Finding(
                        "X3",
                        "escalate",
                        addr,
                        f"{case.capitalize()} Year-5 exit PV ({y5_val:,.2f}) diverges {gap:.1%} (> 25%) from 10Y DCF ({float(c_fv):,.2f})",
                    )
                )
            elif gap > 0.12 + 1e-9:
                findings.append(
                    Finding(
                        "X3",
                        "flag",
                        addr,
                        f"{case.capitalize()} Year-5 exit PV ({y5_val:,.2f}) diverges {gap:.1%} from 10Y DCF ({float(c_fv):,.2f})",
                    )
                )

    # X4: Dual-method cross-check & H-model fade (never BLOCK)
    fade_low: float | None = None
    fade_high: float | None = None
    mult_x4: float | None = None
    if engine in dcf_drivers.ENGINES:
        fl = cast(Mapping[str, Any], outputs.get("fade_low") or {}).get("base")
        fh = cast(Mapping[str, Any], outputs.get("fade_high") or {}).get("base")
        fade_low = float(fl) if is_number(fl) else None
        fade_high = float(fh) if is_number(fh) else None
        mult_x4 = (
            float(inputs["base:exit_multiple"])
            if is_number(inputs.get("base:exit_multiple"))
            else None
        )
    elif engine == "fcff" and inputs.get("terminal_method") != "Perpetuity":
        with contextlib.suppress(KeyError, ValueError, TypeError):
            tc = dcf.terminal_checks(detail)
            if tc is not None:
                fade_low = float(tc["fade_low"]) if is_number(tc.get("fade_low")) else None
                fade_high = float(tc["fade_high"]) if is_number(tc.get("fade_high")) else None
                mult_x4 = float(tc["exit_multiple"]) if is_number(tc.get("exit_multiple")) else None
    if (
        fade_low is not None
        and fade_high is not None
        and mult_x4 is not None
        and fade_low > 0
        and fade_high > 0
    ):
        overshoot = (
            (fade_low - mult_x4) / fade_low
            if mult_x4 < fade_low
            else ((mult_x4 - fade_high) / fade_high if mult_x4 > fade_high else 0.0)
        )
        if overshoot > 0.25:
            findings.append(
                Finding(
                    "X4",
                    "escalate",
                    ("run:outputs:fade_check",),
                    f"Exit multiple {mult_x4:.1f}x is {overshoot:.0%} (> 25%) outside H-model fade band [{fade_low:.1f}x, {fade_high:.1f}x]",
                )
            )
        elif overshoot > 1e-6:
            findings.append(
                Finding(
                    "X4",
                    "flag",
                    ("run:outputs:fade_check",),
                    f"Exit multiple {mult_x4:.1f}x is {overshoot:.0%} outside H-model fade band [{fade_low:.1f}x, {fade_high:.1f}x]",
                )
            )
    cc_raw = outputs.get("cross_check_value")
    cc_base = (
        float(cast(Mapping[str, Any], cc_raw)["base"])
        if isinstance(cc_raw, Mapping) and is_number(cast(Mapping[str, Any], cc_raw).get("base"))
        else (float(cc_raw) if is_number(cc_raw) else None)
    )
    if cc_base is None and engine == "fcff":
        other = "Exit multiple" if inputs.get("terminal_method") == "Perpetuity" else "Perpetuity"
        can_cross = other != "Exit multiple" or (
            is_number(inputs.get("exit_multiple")) and inputs.get("terminal_basis") in dcf.BASES
        )
        if can_cross:
            cc_base = dcf.value_of("fcff", {**inputs, "terminal_method": other})
    base_fv = outputs.get("value_per_share")
    if cc_base is not None and is_number(base_fv) and abs(float(base_fv)) > 1e-6:
        cc_gap = abs(cc_base / float(base_fv) - 1.0)
        if cc_gap > 0.35:
            findings.append(
                Finding(
                    "X4",
                    "escalate",
                    ("run:outputs:cross_check_value",),
                    f"Dual-method cross-check ({cc_base:,.2f}) diverges {cc_gap:.1%} (> 35%) from headline ({float(base_fv):,.2f})",
                )
            )
        elif cc_gap > 0.20:
            findings.append(
                Finding(
                    "X4",
                    "flag",
                    ("run:outputs:cross_check_value",),
                    f"Dual-method cross-check ({cc_base:,.2f}) diverges {cc_gap:.1%} from headline ({float(base_fv):,.2f})",
                )
            )
    if outputs.get("class_check") == "REVIEW":
        findings.append(
            Finding(
                "X4",
                "flag",
                ("run:outputs:class_check",),
                f"Company class check is REVIEW (suggested: {outputs.get('class_suggested')})",
            )
        )
    return findings


def _check_math(ticker: str, engine: str, detail: Mapping[str, Any], value: float) -> list[Finding]:
    """The checks that read a run's own numbers and notes and nothing from the store."""
    inputs = cast(Mapping[str, Any], detail.get("inputs") or {})
    outputs = cast(Mapping[str, Any], detail.get("outputs") or {})
    hist = cast(Mapping[str, Any], detail.get("history") or {})
    return _check_bridge(
        engine,
        inputs,
        outputs,
        cast(Mapping[str, Any], detail.get("scenarios") or {}),
        cast(Mapping[str, Any], detail.get("source") or {}),
        value,
        str(hist.get("currency") or issuers.currency(ticker)).upper(),
    ) + _check_wacc_and_exit(engine, inputs, outputs)


def _check_damodaran_pure(
    ticker: str,
    engine: str,
    detail: Mapping[str, Any],
    *,
    store: KernelStore | None = None,
    quote_currency: str | None = None,
    as_of: str | None = None,
) -> list[Finding]:
    inputs = cast(Mapping[str, Any], detail.get("inputs") or {})
    outputs = cast(Mapping[str, Any], detail.get("outputs") or {})
    scenarios = cast(Mapping[str, Any], detail.get("scenarios") or {})
    source = cast(Mapping[str, Any], detail.get("source") or {})
    hist = cast(Mapping[str, Any], detail.get("history") or {})
    rep_ccy = str(hist.get("currency") or issuers.currency(ticker) or "USD").upper()
    quote_ccy = str(source.get("quote_currency") or quote_currency or "USD").upper()
    day = as_of or dt.date.today().isoformat()
    findings: list[Finding] = []
    findings += _check_terminal_pillar(engine, inputs, outputs, scenarios, store, rep_ccy, as_of)
    findings += _check_reinvestment_pillar(
        engine, inputs, outputs, store=store, ticker=ticker, rep_ccy=rep_ccy, as_of=day
    )
    findings += _check_discount_pillar(
        ticker, engine, inputs, outputs, store, rep_ccy, quote_ccy, as_of
    )
    findings += _check_capital_pillar(ticker, engine, inputs, outputs, source, store, rep_ccy, day)
    findings += _check_near_term_pillar(
        ticker, engine, inputs, outputs, scenarios, detail, store, rep_ccy, quote_ccy, day
    )
    findings += _check_exit_pillar(engine, inputs, outputs, scenarios, detail)
    return findings


def preview_flags(
    ticker: str,
    engine: str,
    preview: Mapping[str, Any],
    *,
    quote_currency: str | None = None,
) -> list[Finding]:
    """The W5-W8 warnings and store-free Damodaran BLOCK/ESCALATE findings ``check_run`` would
    give a preview if saved with its ``source`` (surfaced to Pass 2 of ``dcf_assume``)."""
    value = float(cast(Mapping[str, Any], preview["outputs"])["value_per_share"])
    legacy = [
        f for f in _check_math(ticker, engine, preview, value) if f.id in ("W5", "W6", "W7", "W8")
    ]
    damodaran = [
        f
        for f in _check_damodaran_pure(ticker, engine, preview, quote_currency=quote_currency)
        if f.severity in ("block", "escalate")
    ]
    # Deduplicate legacy W5/W6/W7 when Damodaran N3/T6/X3 cover the same cells so Pass 2
    # does not receive duplicate bullets for the same defect.
    n3_cells = {f.cells for f in damodaran if f.id == "N3" and "implied_g" in f.words}
    t6_cells = {f.cells for f in damodaran if f.id == "T6"}
    x3_cells = {f.cells for f in damodaran if f.id == "X3"}
    deduped_legacy = [
        f
        for f in legacy
        if not (
            (f.id == "W5" and f.cells in n3_cells)
            or (f.id == "W6" and f.cells in t6_cells)
            or (f.id == "W7" and f.cells in x3_cells)
        )
    ]
    return deduped_legacy + damodaran


def check_run(store: KernelStore, row: sqlite3.Row, *, on: str | None = None) -> Report:
    """Run-native deterministic gate (lean checks + 33 Damodaran corporate-finance checks)."""
    as_of = on or str(row["observed_on"])[:10]
    detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
    engine = str(detail.get("engine") or "")
    inputs = cast(dict[str, Any], detail.get("inputs") or {})
    outputs = cast(dict[str, Any], detail.get("outputs") or {})
    ticker = str(row["ticker"])
    findings = _check_math(ticker, engine, detail, float(row["value"]))
    findings += _check_credit_sleeve(engine, inputs, outputs)
    findings += _check_credit_stub(engine, inputs, outputs)
    findings += _check_history(store, ticker, engine, detail)
    findings += _check_quotes(store, ticker, detail)
    findings += working_capital_findings(engine, inputs, outputs, detail)
    findings += _check_damodaran_pure(
        ticker,
        engine,
        detail,
        store=store,
        quote_currency=str(row["currency"] or "USD"),
        as_of=as_of,
    )
    return Report(tuple(findings))
