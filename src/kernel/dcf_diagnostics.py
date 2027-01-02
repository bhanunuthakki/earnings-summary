"""``dcf_diagnostics``: deterministic post-preview diagnostics for Pass 2 of ``dcf_assume``.

Computes FX/ADR-accurate multiples, implied exit P/E, FX-converted consensus comparisons,
single-pass historical/implied-Q4 checks, W4 working-capital sanity flags, lever monotonicity,
dollar sensitivities, and every ``REVIEW`` flag that Pass 2 must fix or explicitly explain.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from collections.abc import Mapping
from typing import Any, cast

from kernel import (
    dcf,
    dcf_archetypes,
    dcf_check,
    dcf_drivers,
    dcf_history,
    dcf_readiness,
    dcf_terminal,
    facts,
    issuers,
    market,
)
from kernel.store import KernelStore

_CROSS_CHECK_FORMULA = (
    "Gordon perpetuity cross-check uses Year-10 NOPAT (GAAP EBIT + amortization after "
    "long_run_tax_rate): NOPAT * (1 + g) * (1 - g / RONIC) / (WACC - g) * (1 + WACC)^0.5 "
    "(NOT Year-10 UFCF)."
)


def _by_case_round(raw: Any, ndigits: int) -> Any:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return round(float(raw), ndigits)
    if isinstance(raw, dict):
        return {
            k: round(float(v), ndigits)
            for k, v in cast(dict[str, Any], raw).items()
            if isinstance(v, (int, float)) and not isinstance(v, bool)
        }
    return None


def _has_review(raw: Any) -> bool:
    if raw == "REVIEW":
        return True
    if isinstance(raw, dict):
        return any(v == "REVIEW" for v in cast(dict[str, Any], raw).values())
    return False


def _row_ebitda(row: Mapping[str, Any]) -> float | None:
    ebitda = row.get("ebitda")
    if isinstance(ebitda, (int, float)) and not isinstance(ebitda, bool):
        return float(ebitda)
    ebit, da = row.get("ebit"), row.get("da")
    if (
        isinstance(ebit, (int, float))
        and not isinstance(ebit, bool)
        and isinstance(da, (int, float))
        and not isinstance(da, bool)
    ):
        return float(ebit) + float(da)
    return None


def _row_net_income(row: Mapping[str, Any]) -> float | None:
    """GAAP net income (reporting currency millions) from a forecast row."""
    ni = row.get("net_income")
    if isinstance(ni, (int, float)) and not isinstance(ni, bool):
        return float(ni)
    ebit, tax_rate = row.get("ebit"), row.get("tax_rate")
    if not (
        isinstance(ebit, (int, float))
        and not isinstance(ebit, bool)
        and isinstance(tax_rate, (int, float))
        and not isinstance(tax_rate, bool)
    ):
        return None
    after_tax_ebit = float(ebit) * (1.0 - float(tax_rate))
    ofcf, oufcf = row.get("owner_fcf"), row.get("owner_ufcf")
    after_tax_interest = (
        float(ofcf) - float(oufcf)
        if isinstance(ofcf, (int, float))
        and not isinstance(ofcf, bool)
        and isinstance(oufcf, (int, float))
        and not isinstance(oufcf, bool)
        else 0.0
    )
    return after_tax_ebit + after_tax_interest


def _row_gaap_eps(row: Mapping[str, Any], inputs: Mapping[str, Any]) -> float | None:
    """GAAP EPS in reporting currency per ordinary share."""
    eps = row.get("eps")
    if isinstance(eps, (int, float)) and not isinstance(eps, bool):
        return float(eps)
    ni = _row_net_income(row)
    if ni is None:
        return None
    ofcf, ofcf_ps = row.get("owner_fcf"), row.get("owner_fcf_per_share")
    if (
        isinstance(ofcf, (int, float))
        and not isinstance(ofcf, bool)
        and isinstance(ofcf_ps, (int, float))
        and not isinstance(ofcf_ps, bool)
        and abs(float(ofcf_ps)) > 1e-12
    ):
        shares = float(ofcf) / float(ofcf_ps)
    else:
        raw_sh = inputs.get("diluted_shares_m") or inputs.get("shares_m")
        shares = float(raw_sh) if isinstance(raw_sh, (int, float)) and float(raw_sh) > 0 else 0.0
    return ni / shares if shares > 0 else None


def _convert_currency(
    store: KernelStore,
    value: float,
    rep_ccy: str,
    target_ccy: str,
    inputs: Mapping[str, Any],
    on: str,
) -> float | None:
    if rep_ccy == target_ccy:
        return value
    converted = market.to_currency(store, value, rep_ccy, target_ccy, on)
    if converted is not None:
        return float(converted[0])
    if target_ccy == "USD" and isinstance(inputs.get("fx_to_usd"), (int, float)):
        fx = float(inputs["fx_to_usd"])
        if fx > 0:
            return value * fx
    return None


def _current_ev_ebitda(
    inputs: Mapping[str, Any],
    rows: list[dict[str, Any]],
    live_price: float,
) -> dict[str, float]:
    """Current EV / Y1 & Y2 EBITDA in the model's reporting currency (ADR & FX aware)."""
    if not rows or live_price <= 0:
        return {}
    shares_m = float(inputs.get("diluted_shares_m") or inputs.get("shares_m") or 0.0)
    if shares_m <= 0:
        return {}
    local_price = float(
        dcf_drivers._local_price({**inputs, "price": live_price})  # pyright: ignore[reportPrivateUsage]
    )
    debt_m = float(inputs.get("total_debt_m") or inputs.get("debt_m") or 0.0)
    cash_m = float(inputs.get("cash_m") or 0.0)
    strategic_m = float(inputs.get("strategic_investments_m") or 0.0)
    ev_m = local_price * shares_m + debt_m - cash_m - strategic_m
    out: dict[str, float] = {}
    for idx, lbl in ((0, "y1"), (1, "y2")):
        if idx < len(rows):
            ebitda = _row_ebitda(rows[idx])
            if ebitda is not None and ebitda > 0:
                out[lbl] = round(ev_m / ebitda, 2)
    return out


def _consensus_comparison(
    store: KernelStore,
    ticker: str,
    inputs: Mapping[str, Any],
    rows: list[dict[str, Any]],
    rep_ccy: str,
    first_end: dt.date,
    on: str,
) -> list[dict[str, Any]]:
    try:
        est_rows = dcf_readiness.estimates(store, ticker, first_end, on)
    except (KeyError, ValueError, TypeError, dcf.DcfError):
        return []
    adr_ratio = float(inputs.get("adr_ratio") or 1.0)
    comp: list[dict[str, Any]] = []
    for e in est_rows:
        if e.year > len(rows) or not e.value:
            continue
        r = rows[e.year - 1]
        cons_ccy = str(e.row["currency"] or "USD").upper()
        if e.measure == "revenue":
            raw_pairs: list[tuple[str, Any, float]] = [("revenue", r.get("revenue"), 1.0)]
        else:
            eps_mult = adr_ratio if cons_ccy == "USD" else 1.0
            raw_pairs = []
            if isinstance(r.get("non_gaap_eps"), (int, float)):
                raw_pairs.append(("non_gaap_eps", r.get("non_gaap_eps"), eps_mult))
            gaap_eps = _row_gaap_eps(r, inputs)
            if gaap_eps is not None:
                raw_pairs.append(("gaap_eps", gaap_eps, eps_mult))
        for label, model_val, mult in raw_pairs:
            if not isinstance(model_val, (int, float)) or isinstance(model_val, bool):
                continue
            converted = _convert_currency(
                store, float(model_val) * mult, rep_ccy, cons_ccy, inputs, on
            )
            if converted is None:
                continue
            gap = round((converted - e.value) / abs(e.value), 4) if e.value != 0 else None
            comp.append(
                {
                    "year": e.year,
                    "measure": label,
                    "currency": cons_ccy,
                    "model": round(converted, 2),
                    "consensus": round(e.value, 2),
                    "gap_pct": gap,
                    "cite": f"[s:{e.row['id']}]",
                }
            )
    return comp


def _implied_q4_check(
    store: KernelStore,
    ticker: str,
    hist: Mapping[str, Any],
    first_end: dt.date,
    on: str,
) -> tuple[dict[str, Any] | None, bool]:
    hist_ccy = str(hist.get("currency") or "").upper()
    by_k: dict[str, dict[str, Any]] = {
        row["key"]: cast(dict[str, Any], row["cells"])
        for row in cast(list[dict[str, Any]], hist.get("rows") or [])
    }
    iq4_rev: Any = cast(dict[str, Any], by_k.get("revenue", {}).get("implied_q4") or {}).get(
        "value"
    )
    iq4_ebit: Any = cast(dict[str, Any], by_k.get("ebit", {}).get("implied_q4") or {}).get("value")
    iq4_m: Any = cast(dict[str, Any], by_k.get("ebit_margin", {}).get("implied_q4") or {}).get(
        "value"
    )
    if not (isinstance(iq4_rev, (int, float)) and isinstance(iq4_ebit, (int, float))):
        return None, False

    def _same_ccy(ccy: str | None) -> bool:
        return not hist_ccy or not ccy or ccy.upper() == hist_ccy

    def _in_window(end_str: str, lo_days: int, hi_days: int) -> bool:
        delta = (first_end - dt.date.fromisoformat(end_str[:10])).days
        return lo_days <= delta <= hi_days

    def _quarterly(metric_key: str) -> list[facts.ResolvedFact]:
        return sorted(
            (
                f
                for f in facts.get(store, ticker, [metric_key]).facts
                if f.dims == "{}"
                and f.period_end <= on
                and f.period_type
                and f.period_type.startswith("Q")
                and f.value is not None
                and _same_ccy(f.currency)
            ),
            key=lambda f: f.period_end,
        )

    q_revs, q_ebits = _quarterly("fin:revenue"), _quarterly("fin:operating_income")
    info: dict[str, Any] = {
        "implied_q4_revenue_m": round(float(iq4_rev), 1),
        "implied_q4_ebit_m": round(float(iq4_ebit), 1),
        "implied_q4_ebit_margin": round(float(iq4_m), 4)
        if isinstance(iq4_m, (int, float))
        else None,
    }
    flagged = False
    q3_ebits = [f for f in q_ebits if f.period_type == "Q3" and _in_window(f.period_end, 60, 125)]
    q3_revs = [f for f in q_revs if f.period_type == "Q3" and _in_window(f.period_end, 60, 125)]
    if q3_ebits:
        q3_ebit_m = dcf_history.scale_millions(q3_ebits[-1])
        info["q3_ebit_m"] = round(q3_ebit_m, 1)
        info["q3_ebit_cite"] = q3_ebits[-1].cite
        if q3_ebit_m > 0:
            qoq = float(iq4_ebit) / q3_ebit_m - 1.0
            info["qoq_ebit_change_vs_q3"] = round(qoq, 4)
            if abs(qoq) > 0.25:
                flagged = True
        elif float(iq4_ebit) > 0:
            flagged = True
    if q3_revs:
        info["q3_revenue_m"] = round(dcf_history.scale_millions(q3_revs[-1]), 1)
    q4_prior = [f for f in q_ebits if f.period_type == "Q4" and _in_window(f.period_end, 330, 400)]
    if q4_prior:
        p_ebit_m = dcf_history.scale_millions(q4_prior[-1])
        info["prior_q4_ebit_m"] = round(p_ebit_m, 1)
        info["prior_q4_ebit_cite"] = q4_prior[-1].cite
        if p_ebit_m > 0:
            yoy = float(iq4_ebit) / p_ebit_m - 1.0
            info["yoy_ebit_change_vs_prior_q4"] = round(yoy, 4)
            if abs(yoy) > 0.30:
                flagged = True
        elif float(iq4_ebit) > 0:
            flagged = True
    return info, flagged


def compute(
    store: KernelStore,
    ticker: str,
    engine: str,
    base_row: sqlite3.Row,
    inputs: Mapping[str, Any],
    preview: Mapping[str, Any],
    spec: dcf_drivers.Spec | None,
    on: str,
) -> tuple[dict[str, Any], list[str]]:
    """Deterministic post-preview diagnostics and the list of open ``REVIEW`` flag keys that
    Pass 2 must either fix or explicitly explain in ``review_reasons``."""
    outputs = cast(dict[str, Any], preview.get("outputs") or {})
    scenarios = cast(dict[str, Any], preview.get("scenarios") or {})
    rows = cast(list[dict[str, Any]], outputs.get("rows") or [])
    quote = store.series(f"price:{issuers.kernel_ticker(ticker)}", end=on, latest_only=True)
    live_price = (
        float(quote[0]["value"])
        if quote and quote[0]["value"] is not None
        else float(inputs.get("price") or 0.0)
    )
    price_cite = f"[s:{quote[0]['id']}]" if quote and quote[0]["value"] is not None else None
    base_val = float(outputs.get("value_per_share") or 0.0)
    prior_val = float(base_row["value"]) if base_row["value"] is not None else None

    cc_raw: Any = outputs.get("cross_check_value")
    cc_detail: dict[str, Any] = {}
    if engine == "fcff":
        on_growth = inputs.get("terminal_method") == "Perpetuity"
        cc_method = "exit_multiple" if on_growth else "perpetuity"
        other_method = "Exit multiple" if on_growth else "Perpetuity"
        cc_by_case: dict[str, float] = {}
        for case in ("bear", "base", "bull"):
            case_val = cast(dict[str, Any], scenarios.get(case) or {}).get("value_per_share")
            if not isinstance(case_val, (int, float)) or isinstance(case_val, bool):
                cc_detail[case] = None
                continue
            if case == "base":
                case_in = dict(inputs)
            else:
                seed_d = dcf.BEAR_SEED if case == "bear" else dcf.BULL_SEED
                deltas = cast(
                    Mapping[str, Any],
                    cast(dict[str, Any], scenarios.get(case) or {}).get("deltas")
                    or {k: inputs.get(f"{case}:{k}", v) for k, v in seed_d.items()},
                )
                case_in = dcf.shift("fcff", inputs, case, deltas)
            can_cross = not on_growth or (
                isinstance(case_in.get("exit_multiple"), (int, float))
                and not isinstance(case_in.get("exit_multiple"), bool)
                and case_in.get("terminal_basis") in dcf.BASES
            )
            other_val = (
                dcf.value_of("fcff", {**case_in, "terminal_method": other_method})
                if can_cross
                else None
            )
            if other_val is not None:
                cc_by_case[case] = other_val
                gap_pct = (other_val - float(case_val)) / abs(float(case_val)) if case_val else None
                cc_detail[case] = {
                    "method": cc_method,
                    "value_per_share": round(other_val, 2),
                    "gap_pct": round(gap_pct, 4) if gap_pct is not None else None,
                }
            else:
                cc_detail[case] = None
        if cc_raw is None and cc_by_case:
            cc_raw = cc_by_case
    elif engine in dcf_drivers.ENGINES and isinstance(cc_raw, dict):
        cc_method = "exit_multiple" if inputs.get("company_class") == "mature" else "perpetuity"
        for case in ("bear", "base", "bull"):
            case_val = cast(dict[str, Any], scenarios.get(case) or {}).get("value_per_share")
            other_val = cast(dict[str, Any], cc_raw).get(case)
            if (
                isinstance(case_val, (int, float))
                and not isinstance(case_val, bool)
                and isinstance(other_val, (int, float))
                and not isinstance(other_val, bool)
            ):
                gap_pct = (
                    (float(other_val) - float(case_val)) / abs(float(case_val))
                    if case_val
                    else None
                )
                cc_detail[case] = {
                    "method": cc_method,
                    "value_per_share": round(float(other_val), 2),
                    "gap_pct": round(gap_pct, 4) if gap_pct is not None else None,
                }
            else:
                cc_detail[case] = None
    cc_base_raw: Any = (
        cast(dict[str, Any], cc_raw).get("base") if isinstance(cc_raw, dict) else cc_raw
    )
    cc_base = (
        float(cc_base_raw)
        if isinstance(cc_base_raw, (int, float)) and not isinstance(cc_base_raw, bool)
        else None
    )

    ronic_eff_raw = outputs.get("ronic_effective")
    ronic_eff = _by_case_round(ronic_eff_raw, 4) if isinstance(ronic_eff_raw, Mapping) else None
    base_ronic_raw = (
        cast(Mapping[str, Any], ronic_eff_raw).get("base")
        if isinstance(ronic_eff_raw, Mapping)
        else None
    )
    base_ronic = (
        round(float(base_ronic_raw), 4)
        if isinstance(base_ronic_raw, (int, float)) and not isinstance(base_ronic_raw, bool)
        else inputs.get("base:ronic", inputs.get("ronic", dcf_terminal.RONIC))
    )
    terminal_checks: dict[str, Any] = {
        "implied_g": _by_case_round(outputs.get("implied_g"), 4),
        "implied_g_check": outputs.get("implied_g_check"),
        "fade_low": _by_case_round(outputs.get("fade_low"), 2),
        "fade_high": _by_case_round(outputs.get("fade_high"), 2),
        "fade_check": outputs.get("fade_check"),
        "risk_free_rate": inputs.get("risk_free_rate"),
        "long_run_g": inputs.get("long_run_g", dcf_terminal.LONG_RUN_G),
        "ronic": base_ronic,
        "cross_check_formula": _CROSS_CHECK_FORMULA,
    }
    if ronic_eff:
        terminal_checks["ronic_effective"] = ronic_eff
    if outputs.get("new_capital_return") is not None:
        terminal_checks["new_capital_return"] = _by_case_round(outputs.get("new_capital_return"), 4)
    if outputs.get("early_capital_return") is not None:
        terminal_checks["early_capital_return"] = _by_case_round(
            outputs.get("early_capital_return"), 4
        )
    if outputs.get("late_capital_return") is not None:
        terminal_checks["late_capital_return"] = _by_case_round(
            outputs.get("late_capital_return"), 4
        )
    late_cap = outputs.get("late_capital_return")
    bear_late = (
        cast(Mapping[str, Any], late_cap).get("bear") if isinstance(late_cap, Mapping) else None
    )
    base_late = (
        cast(Mapping[str, Any], late_cap).get("base") if isinstance(late_cap, Mapping) else None
    )
    terminal_checks["bear_late_roic_inversion"] = (
        isinstance(bear_late, (int, float))
        and not isinstance(bear_late, bool)
        and isinstance(base_late, (int, float))
        and not isinstance(base_late, bool)
        and float(bear_late) > float(base_late) + 0.005
    )
    if outputs.get("capex_intensity_fade") is not None:
        terminal_checks["capex_intensity_fade"] = _by_case_round(
            outputs.get("capex_intensity_fade"), 4
        )
    if outputs.get("new_capital_check") is not None:
        terminal_checks["new_capital_check"] = outputs.get("new_capital_check")
    if outputs.get("class_suggested") is not None:
        terminal_checks["class_suggested"] = outputs.get("class_suggested")
    if outputs.get("class_check") is not None:
        terminal_checks["class_check"] = outputs.get("class_check")
    if isinstance(outputs.get("terminal_growth"), (int, float)):
        terminal_checks["terminal_growth"] = round(float(outputs["terminal_growth"]), 4)
    if engine == "fcff":
        raw_curve = outputs.get("growth_fade_curvature", inputs.get("growth_fade_curvature", 2.0))
        if isinstance(raw_curve, (int, float)) and not isinstance(raw_curve, bool):
            terminal_checks["growth_fade_curvature"] = round(float(raw_curve), 4)
        if (
            tc := dcf.terminal_checks({"engine": engine, "inputs": inputs, "outputs": outputs})
        ) is not None:
            for k in ("implied_g", "fade_low", "fade_high"):
                if terminal_checks.get(k) is None and isinstance(tc.get(k), (int, float)):
                    terminal_checks[k] = round(float(tc[k]), 4 if k == "implied_g" else 2)
            for k in ("implied_g_check", "fade_check"):
                if terminal_checks.get(k) is None and tc.get(k) is not None:
                    terminal_checks[k] = tc[k]

    diag: dict[str, Any] = {
        "base_value_per_share": round(base_val, 2),
        "scenarios": {
            k: round(float(cast(float, v["value_per_share"])), 2)
            for k, v in scenarios.items()
            if isinstance(v, dict) and isinstance(v.get("value_per_share"), (int, float))
        },
        "live_price": round(live_price, 2) if live_price else None,
        "live_price_cite": price_cite,
        "upside_per_share": round(base_val - live_price, 2) if live_price > 0 else None,
        "upside_vs_live_price": round(base_val / live_price - 1.0, 4) if live_price > 0 else None,
        "prior_run_cite": f"[s:{base_row['id']}]",
        "prior_value_per_share": round(prior_val, 2) if prior_val else None,
        "change_vs_prior": round(base_val / prior_val - 1.0, 4)
        if prior_val and prior_val > 0
        else None,
        "wacc": round(float(outputs["wacc"]), 4)
        if isinstance(outputs.get("wacc"), (int, float))
        else None,
        "cost_of_equity": round(float(outputs["cost_of_equity"]), 4)
        if isinstance(outputs.get("cost_of_equity"), (int, float))
        else None,
        "cross_check_value": round(cc_base, 2) if cc_base is not None else None,
        "cross_check_value_by_case": _by_case_round(cc_raw, 2),
        **({"cross_check": cc_detail} if cc_detail else {}),
        **(
            {"growth_fade_curvature": terminal_checks["growth_fade_curvature"]}
            if "growth_fade_curvature" in terminal_checks
            else {}
        ),
        "terminal_checks": terminal_checks,
    }
    if isinstance(outputs.get("exit"), dict):
        diag["exit_by_case"] = {
            case: {
                h: {
                    "exit_multiple": e.get("exit_multiple"),
                    "implied_exit_pe": _by_case_round(e.get("implied_exit_pe"), 2),
                    "implied_exit_pe_basis": e.get("implied_exit_pe_basis"),
                    "implied_g": round(float(cast(float, e["implied_g"])), 4)
                    if isinstance(e.get("implied_g"), (int, float))
                    else None,
                    "exit_ev_ufcf": round(float(cast(float, e["exit_ev_ufcf"])), 2)
                    if isinstance(e.get("exit_ev_ufcf"), (int, float))
                    else None,
                    "irr": round(float(cast(float, e["irr"])), 4)
                    if isinstance(e.get("irr"), (int, float))
                    else None,
                }
                for h, e in cast(dict[str, Any], horizons).items()
                if isinstance(e, dict)
            }
            for case, horizons in cast(dict[str, Any], outputs["exit"]).items()
            if isinstance(horizons, dict)
        }

    review_flags: list[str] = []
    if _has_review(outputs.get("implied_g_check")):
        review_flags.append("implied_g")
    if _has_review(outputs.get("fade_check")):
        review_flags.append("fade_check")
    if _has_review(outputs.get("class_check")):
        review_flags.append("class_check")
    if _has_review(outputs.get("new_capital_check")):
        review_flags.append("new_capital_check")
    for k, v in outputs.items():
        if (
            k.endswith("_check")
            and k not in ("implied_g_check", "fade_check", "class_check", "new_capital_check")
            and _has_review(v)
        ):
            review_flags.append(k)
    if cc_base is not None and base_val > 0 and abs(cc_base / base_val - 1.0) > 0.15:
        diag["cross_check_gap"] = round(cc_base / base_val - 1.0, 4)
        review_flags.append("cross_check_gap")
    if isinstance(outputs.get("exit"), dict):
        ex = cast(dict[str, Any], outputs["exit"])
        for h in ("5", "10"):
            base_gh: Any = cast(
                dict[str, Any], cast(dict[str, Any], ex.get("base") or {}).get(h) or {}
            ).get("implied_g")
            bear_gh: Any = cast(
                dict[str, Any], cast(dict[str, Any], ex.get("bear") or {}).get(h) or {}
            ).get("implied_g")
            if (
                isinstance(base_gh, (int, float))
                and isinstance(bear_gh, (int, float))
                and bear_gh > base_gh + dcf_terminal.BEAR_IMPLIED_G_TOLERANCE
            ):
                if "bear_implied_g_above_base" not in review_flags:
                    review_flags.append("bear_implied_g_above_base")
                break
        # Track Bear cumulative cash floor from paid-out Bear flows [[t, amount], ...] (skipping t=0 -mktcap and final exit_equity_m)
        bear_10 = cast(dict[str, Any], cast(dict[str, Any], ex.get("bear") or {}).get("10") or {})
        bear_flows = bear_10.get("flows")
        bear_exit_eq = bear_10.get("exit_equity_m")
        open_cash = inputs.get("cash_m")
        if (
            isinstance(bear_flows, list)
            and len(cast(list[Any], bear_flows)) >= 2
            and isinstance(bear_exit_eq, (int, float))
            and isinstance(open_cash, (int, float))
        ):
            running = float(open_cash)
            bear_neg: list[dict[str, Any]] = []
            annual_pairs = cast(list[Any], bear_flows)[1:]
            for idx, pair in enumerate(annual_pairs, 1):
                if isinstance(pair, list) and len(cast(list[Any], pair)) == 2:
                    amt = cast(list[Any], pair)[1]
                    if isinstance(amt, (int, float)):
                        cf = float(amt) - (float(bear_exit_eq) if idx == len(annual_pairs) else 0.0)
                        running += cf
                        if running < 0:
                            bear_neg.append({"year": idx, "cash_m": round(running, 1)})
            if bear_neg:
                diag["bear_negative_cash_years"] = bear_neg

    cash_vals = [
        (int(r["year"]), float(r["cash"]))
        for r in rows
        if isinstance(r.get("cash"), (int, float)) and isinstance(r.get("year"), (int, float))
    ]
    if cash_vals:
        min_yr, min_cash = min(cash_vals, key=lambda pair: pair[1])
        diag["base_min_cash"] = {"year": min_yr, "cash_m": round(min_cash, 1)}
        if min_cash < 0:
            diag["negative_cash_years"] = [
                {"year": yr, "cash_m": round(c, 1)} for yr, c in cash_vals if c < 0
            ]
            review_flags.append("negative_cash_floor")

    if spec is not None:
        v_shaped: list[dict[str, Any]] = []
        for v in spec.levers:
            for case in dcf_drivers.CASES:
                vals = [inputs.get(f"{case}:{v.key}:y{y}") for y in dcf_archetypes.ANCHORS]
                if not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in vals):
                    continue
                nums = [float(cast(float, x)) for x in vals]
                thresh = 15.0 if v.unit == "days" else (0.05 - 1e-9 if v.unit == "pct" else 0.0)
                if thresh <= 0:
                    continue
                for idx in range(len(nums) - 2):
                    d1, d2 = nums[idx + 1] - nums[idx], nums[idx + 2] - nums[idx + 1]
                    if d1 * d2 < 0 and abs(d1) >= thresh and abs(d2) >= thresh:
                        v_shaped.append(
                            {"case": case, "lever": v.key, "anchors": [round(n, 4) for n in nums]}
                        )
                        break
        if v_shaped:
            diag["non_monotonic_levers"] = v_shaped
            review_flags.append("non_monotonic_lever")

    # Single-pass model_history: reuse preview["history"] when present so W4 & implied Q4 align
    hist: Mapping[str, Any] | None = (
        cast(Mapping[str, Any], preview["history"])
        if isinstance(preview.get("history"), Mapping)
        else None
    )
    if hist is None and engine in dcf_drivers.ENGINES and "fiscal_year_end" in inputs:
        try:
            hist = dcf_history.model_history(
                store, ticker, engine, inputs, on=on, spec=spec, outputs=outputs
            )
        except (KeyError, ValueError, TypeError, dcf.DcfError):
            hist = None
    detail_with_hist: Mapping[str, Any] = (
        preview if "history" in preview or hist is None else {**preview, "history": hist}
    )

    try:
        wc_flags = [
            str(f)
            for f in dcf_check.working_capital_findings(engine, inputs, outputs, detail_with_hist)
        ]
        if wc_flags:
            diag["wc_flags"] = wc_flags
            review_flags.append("wc_sanity")
    except (KeyError, ValueError, TypeError, dcf.DcfError):
        pass

    try:
        ranked = dcf_readiness.judgments(engine, inputs)
        deduped: list[dict[str, Any]] = []
        seen_effects: set[float] = set()
        for j in ranked:
            eff = round(j.effect, 2)
            if eff in seen_effects:
                continue
            seen_effects.add(eff)
            deduped.append(
                {
                    "rank": len(deduped) + 1,
                    "key": j.key,
                    "label": j.label,
                    "effect_per_share": eff,
                }
            )
            if len(deduped) >= 5:
                break
        diag["largest_judgments_per_share"] = deduped
        if live_price > 0:
            ex_j = next((j for j in ranked if "exit_multiple" in str(j.key)), None)
            if ex_j is not None and abs(float(ex_j.effect)) > 1e-6:
                diag["upside_to_exit_multiple_ratio"] = round(
                    (base_val - live_price) / abs(float(ex_j.effect)), 2
                )
    except (KeyError, ValueError, TypeError, dcf.DcfError):
        pass

    try:
        if isinstance(inputs.get("risk_free_rate"), (int, float)):
            bumped = {**inputs, "risk_free_rate": float(inputs["risk_free_rate"]) + 0.01}
            bumped_val = dcf.value_of(engine, bumped)
            if isinstance(bumped_val, (int, float)) and base_val > 0:
                diag["risk_free_plus_100bps_effect_per_share"] = round(
                    float(bumped_val) - base_val, 2
                )
    except (KeyError, ValueError, TypeError, dcf.DcfError):
        pass

    try:
        if inputs.get("overlay") and inputs.get("open:credit_book_m"):
            y1_share = float(dcf_archetypes.yearly(inputs, "credit_funded_share", 1))
            varies = any(
                abs(float(dcf_archetypes.yearly(inputs, "credit_funded_share", y)) - y1_share)
                > 1e-4
                for y in range(2, dcf_archetypes.YEARS + 1)
            )
            if varies:
                flat_funded = {
                    k: v
                    for k, v in inputs.items()
                    if k != "credit_funded_share" and not k.startswith("credit_funded_share:")
                }
                flat_funded["credit_funded_share"] = y1_share
                flat_val = dcf.value_of(engine, flat_funded)
                if isinstance(flat_val, (int, float)) and base_val > 0:
                    diag["credit_funded_share_flat_y1_effect_per_share"] = round(
                        float(flat_val) - base_val, 2
                    )
    except (KeyError, ValueError, TypeError, dcf.DcfError):
        pass

    if ev_ebitda := _current_ev_ebitda(inputs, rows, live_price):
        diag["current_ev_ebitda"] = ev_ebitda

    if rows and "fiscal_year_end" in inputs:
        first_end = dt.date.fromordinal(int(inputs["fiscal_year_end"]))
        hist_has_reported = hist is not None and any(
            cell.get("tier") == "reported"
            for r in cast(list[dict[str, Any]], hist.get("rows") or [])
            for cell in cast(dict[str, dict[str, Any]], r.get("cells") or {}).values()
        )
        hist_ccy = str(hist.get("currency") or "").upper() if hist is not None else ""
        rep_ccy = (
            hist_ccy
            if hist_has_reported and hist_ccy
            else str(issuers.currency(ticker) or "USD").upper()
        )
        if comp := _consensus_comparison(store, ticker, inputs, rows, rep_ccy, first_end, on):
            diag["consensus_vs_model"] = comp
        if hist is not None:
            try:
                iq4_info, q4_flagged = _implied_q4_check(store, ticker, hist, first_end, on)
                if iq4_info is not None:
                    diag["implied_q4"] = iq4_info
                if q4_flagged:
                    review_flags.append("implied_q4")
            except (KeyError, ValueError, TypeError, dcf.DcfError):
                pass

    return diag, review_flags
