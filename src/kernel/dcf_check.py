"""``dcf_check``: the lean deterministic run-native DCF gate (M1-M4, E1-E2, W1, W4, C1-C4).

``check_run`` checks a stored DCF run directly against the store — no ``.xlsx`` workbook is
required. A **block** says the run has a math or evidence defect; a **flag** says the run is
valid and surfaces a warning for the owner.
"""

from __future__ import annotations

import contextlib
import json
import math
import re
import sqlite3
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any, TypeGuard, cast

from kernel import dcf_drivers, dcf_exit, dcf_history, dcf_terminal, issuers
from kernel.store import KernelStore

CLOSE = 1e-6
_CASES = ("bear", "base", "bull")


def is_number(value: Any) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _apart(a: float, b: float) -> bool:
    return abs(a - b) > CLOSE * max(1.0, abs(a), abs(b))


@dataclass(frozen=True)
class Finding:
    id: str
    severity: str  # block or flag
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
    def flags(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "flag"]

    @property
    def ok(self) -> bool:
        return not self.blocks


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


def _note_text(value: Any, named: bool = False) -> Iterator[tuple[str, bool]]:
    if isinstance(value, str):
        for sentence in re.split(r"[;\n]|\.\s+", value):
            yield sentence, named
    elif isinstance(value, Mapping):
        for key, child in cast(Mapping[str, Any], value).items():
            yield from _note_text(child, named or key == "strategic_investments_m")
    elif isinstance(value, list):
        for child in cast(list[Any], value):
            yield from _note_text(child, named)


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


def _check_credit_sleeve(
    engine: str, inputs: Mapping[str, Any], outputs: Mapping[str, Any]
) -> list[Finding]:
    """C1 (missing allowance on provisioning credit book), C2 (thin net-loan cover), C3 (negative implied write-offs)."""
    if (
        engine != "driver:take_rate"
        or not inputs.get("overlay")
        or float(inputs.get("open:credit_book_m") or 0.0) <= 0
    ):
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


def _check_fy1_stub(
    engine: str, inputs: Mapping[str, Any], outputs: Mapping[str, Any]
) -> list[Finding]:
    """Block a FY1 forecast whose full-year revenue is at or below reported YTD actual revenue."""
    if not engine.startswith(dcf_drivers.PREFIX):
        return []
    ytd_q = float(inputs.get("ytd:quarters") or 0.0)
    ytd_rev = inputs.get("ytd:revenue_m")
    if ytd_q <= 0 or not is_number(ytd_rev) or float(ytd_rev) <= 0:
        return []
    findings: list[Finding] = []
    fy1_stub = outputs.get("fy1_stub")
    if isinstance(fy1_stub, Mapping):
        for case, info in cast(Mapping[str, Any], fy1_stub).items():
            if not isinstance(info, Mapping):
                continue
            stub_rev = cast(Mapping[str, Any], info).get("stub_revenue_m")
            if is_number(stub_rev) and float(stub_rev) <= 0:
                fy_rev = float(ytd_rev) + float(stub_rev)
                findings.append(
                    Finding(
                        "S1",
                        "block",
                        ("run:inputs:ytd:revenue_m",),
                        f"FY1 {case} revenue ({fy_rev:,.0f}m) is at or below reported YTD actual "
                        f"revenue ({float(ytd_rev):,.0f}m); implied stub revenue is "
                        f"{float(stub_rev):+,.0f}m",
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


def preview_flags(ticker: str, engine: str, preview: Mapping[str, Any]) -> list[Finding]:
    """The W5-W8 flags ``check_run`` would give a preview if it were saved with its ``source``."""
    value = float(cast(Mapping[str, Any], preview["outputs"])["value_per_share"])
    return [
        f for f in _check_math(ticker, engine, preview, value) if f.id in ("W5", "W6", "W7", "W8")
    ]


def check_run(store: KernelStore, row: sqlite3.Row, *, on: str | None = None) -> Report:
    """Run-native deterministic gate (lean checks directly on a stored DCF run)."""
    del on
    detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
    engine = str(detail.get("engine") or "")
    inputs = cast(dict[str, Any], detail.get("inputs") or {})
    outputs = cast(dict[str, Any], detail.get("outputs") or {})
    ticker = str(row["ticker"])
    findings = _check_math(ticker, engine, detail, float(row["value"]))
    findings += _check_fy1_stub(engine, inputs, outputs)
    findings += _check_credit_sleeve(engine, inputs, outputs)
    findings += _check_credit_stub(engine, inputs, outputs)
    findings += _check_history(store, ticker, engine, detail)
    findings += _check_quotes(store, ticker, detail)
    findings += working_capital_findings(engine, inputs, outputs, detail)
    return Report(tuple(findings))
