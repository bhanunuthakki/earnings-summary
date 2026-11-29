"""``dcf.*``: dated DCF and reverse DCF runs, with the editor and sheet export/import.

Owner decision (2026-11-29): full parity with the legacy DCF (``src/dcf``, ``dcf_runs``), the
editor, sheet import and export, and the MELI workbook. This module ports the function, not
the structure: five engines over one flat input set, each run stored as a ``dcf`` series row
(value per share in USD, ``detail_json`` holding the engine, every input, the outputs, the
bull/base/bear scenarios with weights, the market-implied levers and a sensitivity grid). An
edit or a refresh is a new row; nothing is updated in place. Importing legacy runs is the
bridge in ``dcf_legacy`` (deleted at K9).

Engines (legacy name):
- ``fcff`` (``redesign_fcff_v1``): segment revenue with a convex growth fade, margin ramp over
  the consensus window, D&A and capex ratios, 0.5% working capital, after-tax SBC, an exit
  multiple or perpetuity terminal, CAPM WACC with market-value weights, FX to USD.
- ``meli_sotp`` (``meli_platform_sotp_v1``): Commerce + Fintech-payments FCFF plus the credit
  book's FCFE with a Gordon terminal.
- ``platform_fcfe`` (``nu_platform_fcfe_v1``): customers x ARPAC, credit-book capital, FCFE.
- ``holdco_sotp`` (``holdco_sotp_v1``): BN's five-part net asset value.
- ``bank_excess_return`` (``bank_excess_return_v1``): residual income on book equity.
- ``onon_economic_fcff`` (``onon_economic_fcff_v1``): ON's five-year economic FCFF
  (``dcf_onon``), with its own bear/base/bull cases, Gordon grid and stresses.
- ``legacy_value``: a legacy run's stored values carried over when its inputs cannot be
  rebuilt to the cent (``dcf_legacy.import_all`` says why); edits start a new FCFF run.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import math
import random
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from kernel import dcf_onon, market
from kernel.store import KernelStore

PUBLISHER = "kernel.dcf"
YEARS = 10
NWC_PCT = 0.005
LEVERS = ("growth_near", "growth_term", "margin_near", "margin_term", "exit_multiple", "terminal_g")
BULL_SEED = dict(zip(LEVERS, (0.03, 0.01, 0.01, 0.02, 2.0, 0.005), strict=True))
BEAR_SEED = {k: -v for k, v in BULL_SEED.items()}
WEIGHTS = {"bull": 0.25, "base": 0.5, "bear": 0.25}
Inputs = dict[str, Any]


class DcfError(ValueError):
    """An input set the engine cannot value (stated, never repaired)."""


def _fade(near: float, term: float, t: int, n: int, curvature: float = 2.0) -> float:
    """Convex growth fade: year 1 = near, year n = term, front-loaded deceleration."""
    return near if n <= 1 else term + (near - term) * ((n - t) / (n - 1)) ** curvature


def _ramp(near: float, term: float, t: int, n: int) -> float:
    return near if n <= 1 else near + (term - near) * (t - 1) / (n - 1)


def capm(i: Mapping[str, Any], beta_key: str = "beta") -> float:
    f = _nums(i)
    return (
        f["risk_free_rate"]
        + f[beta_key] * f["equity_risk_premium"]
        + f.get("country_risk_premium", 0.0)
    )


# --- engines ---------------------------------------------------------------------------------


def _nums(i: Mapping[str, Any]) -> dict[str, float]:
    return {k: float(v) for k, v in i.items() if isinstance(v, (int, float))}


def segments(i: Mapping[str, Any]) -> list[str]:
    return [k.split(":")[1] for k in i if k.startswith("seg:") and k.endswith(":base")]


def fcff_wacc(i: Mapping[str, Any]) -> float:
    f = _nums(i)
    cap = f["price"] * f["diluted_shares_m"]
    weight = cap / (cap + f["total_debt_m"]) if cap + f["total_debt_m"] > 0 else 1.0
    return weight * capm(f) + (1 - weight) * f["cost_of_debt"] * (1 - f["tax_rate"])


def fcff(i: Mapping[str, Any]) -> dict[str, Any]:
    f, names, n = _nums(i), segments(i), YEARS
    tax, curve, steps = f["tax_rate"], f.get("growth_fade_curvature", 2.0), f["consensus_years"] - 1
    seg = {s: f[f"seg:{s}:base"] for s in names}
    near_sbc, term_sbc = f.get("near_sbc_pct", 0.0), f.get("terminal_sbc_pct", 0.0)
    rows: list[dict[str, float]] = []
    for j in range(n):
        for s in names:
            near, term = f[f"seg:{s}:near"], f[f"seg:{s}:term"]
            seg[s] *= 1 + term + (near - term) * ((n - 1 - j) / (n - 1)) ** curve
        rev = sum(seg.values())
        margin = f["near_op_margin"] + (f["terminal_op_margin"] - f["near_op_margin"]) * min(
            1.0, j / steps if steps > 0 else 1.0
        )
        rows.append(
            {"year": j + 1, "revenue": rev, "ebit": rev * margin, "da": rev * f["da_ratio"]}
        )
    capex_da0, previous = (
        f["capex_y1_m"] / (rows[0]["da"] or 1.0),
        sum(f[f"seg:{s}:base"] for s in names),
    )
    for j, r in enumerate(rows):
        r["capex"] = r["da"] * (capex_da0 + (f["terminal_capex_da"] - capex_da0) * j / (n - 1))
        sbc = (near_sbc + (term_sbc - near_sbc) * j / (n - 1)) * r["revenue"] * (1 - tax)
        r["fcf"] = (
            r["ebit"] * (1 - tax) + r["da"] - r["capex"] - (r["revenue"] - previous) * NWC_PCT - sbc
        )
        previous = r["revenue"]
    wacc, last = f.get("wacc_override") or fcff_wacc(i), rows[-1]
    if i["terminal_method"] == "Perpetuity":
        g = f["terminal_growth_g"]
        if wacc <= g:
            raise DcfError(f"perpetuity needs WACC {wacc:.4f} above terminal growth {g:.4f}")
        metric, multiple = last["fcf"], (1 + g) / (wacc - g)
    else:
        ebitda = last["ebit"] - term_sbc * last["revenue"] + last["da"]
        basis = {
            "EV/EBITDA": ebitda,
            "EV/Sales": last["revenue"],
            "EV/EBIT": last["ebit"],
            "EV/FCF": last["fcf"],
        }
        metric, multiple = basis[str(i["terminal_basis"])], f["exit_multiple"]
    if multiple <= 0:
        raise DcfError("terminal multiple must be positive")
    pv = sum(r["fcf"] / (1 + wacc) ** (k + 1) for k, r in enumerate(rows))
    pv_tv = metric * multiple / (1 + wacc) ** n
    equity = pv + pv_tv + f["cash_m"] - f["total_debt_m"]
    per_share = equity / f["diluted_shares_m"]
    return {
        "value_per_share": per_share * f.get("fx_to_usd", 1.0),
        "value_per_share_reporting": per_share,
        "wacc": wacc,
        "operating_value_m": pv + pv_tv,
        "equity_value_m": equity,
        "terminal_share": pv_tv / (pv + pv_tv) if pv + pv_tv else 0.0,
        "rows": rows,
    }


def meli_sotp(i: Mapping[str, Any]) -> dict[str, Any]:
    f = _nums(i)
    n, tax = int(f["years"]), f["tax"]
    wacc = capm(f, "beta_op") if f.get("derive_capm") else f["wacc"]
    ke = capm(f, "beta_credit") if f.get("derive_capm") else f["credit_ke"]
    comm, fpay, book = f["comm_rev0"], f["fpay_rev0"], f["cb0"]
    op_prev, cap_prev = comm + fpay, f["cap_ratio"] * book
    rows: list[dict[str, float]] = []
    pv_op = pv_cr = 0.0
    for t in range(1, n + 1):
        comm *= 1 + _fade(f["comm_g_near"], f["comm_g_term"], t, n)
        fpay *= 1 + _fade(f["fpay_g_near"], f["fpay_g_term"], t, n)
        op_rev = comm + fpay
        ebit = comm * _ramp(f["comm_margin_near"], f["comm_margin_term"], t, n)
        ebit += fpay * _ramp(f["fpay_margin_near"], f["fpay_margin_term"], t, n)
        capex = op_rev * _ramp(f["capex_pct_near"], f["capex_pct_term"], t, n)
        fcf = ebit * (1 - tax) + op_rev * f["da_pct"] - capex - (op_rev - op_prev) * f["nwc_pct"]
        new_book = book * (1 + _fade(f["cbg_near"], f["cbg_term"], t, n))
        spread = _ramp(f["nimal_near"], f["nimal_term"], t, n) - f["credit_opex_ratio"]
        credit_ni = (new_book + book) / 2 * spread * (1 - tax)
        capital = f["cap_ratio"] * new_book
        pv_op += fcf / (1 + wacc) ** t
        pv_cr += (credit_ni - (capital - cap_prev)) / (1 + ke) ** t
        rows.append(
            {
                "year": t,
                "commerce_revenue": comm,
                "fintech_revenue": fpay,
                "operating_revenue": op_rev,
                "operating_ebit": ebit,
                "operating_fcff": fcf,
                "credit_book": new_book,
                "credit_net_income": credit_ni,
                "credit_fcfe": credit_ni - (capital - cap_prev),
            }
        )
        op_prev, book, cap_prev = op_rev, new_book, capital
    last = rows[-1]
    ebitda = last["operating_ebit"] + last["operating_revenue"] * f["da_pct"]
    operating = pv_op + ebitda * f["op_exit_ebitda_mult"] / (1 + wacc) ** n
    g, roe = f["credit_g_term"], f["credit_terminal_roe"]
    credit = pv_cr + last["credit_net_income"] * (1 + g) * (1 - g / roe) / (ke - g) / (1 + ke) ** n
    equity = operating + f["net_cash"] + credit
    return {
        "value_per_share": equity / f["shares"],
        "wacc": wacc,
        "credit_ke": ke,
        "operating_ev_m": operating,
        "credit_equity_value_m": credit,
        "equity_value_m": equity,
        "rows": rows,
    }


def platform_fcfe(i: Mapping[str, Any]) -> dict[str, Any]:
    f = _nums(i)
    n, ke = int(f["years"]), capm(f) if f.get("derive_ke_capm") else f["ke"]
    cust, arpac, book, equity = f["cust0"], f["arpac0"], f["cb0"], f["eq0"]
    cap_prev = f["cap_ratio"] * book
    rows: list[dict[str, float]] = []
    pv = pv_ri = 0.0
    for t in range(1, n + 1):
        cust *= 1 + _ramp(f["custg_near"], f["custg_term"], t, n)
        arpac *= 1 + _ramp(f["arpacg_near"], f["arpacg_term"], t, n)
        rev = cust * f["activity"] * arpac * 12.0
        gp = rev * _ramp(f["gpm_near"], f["gpm_term"], t, n)
        ni = (gp - rev * _ramp(f["opex_near"], f["opex_term"], t, n)) * (1 - f["tax"])
        book *= 1 + _ramp(f["cbg_near"], f["cbg_term"], t, n)
        capital = f["cap_ratio"] * book
        pv += (ni - (capital - cap_prev)) / (1 + ke) ** t
        pv_ri += (ni - ke * equity) / (1 + ke) ** t
        equity += ni
        rows.append(
            {
                "year": t,
                "customers_m": cust,
                "arpac": arpac,
                "revenue": rev,
                "gross_profit": gp,
                "net_income": ni,
                "credit_book": book,
                "fcfe": ni - (capital - cap_prev),
            }
        )
        cap_prev = capital
    last, df, g = rows[-1], 1 / (1 + ke) ** n, f["g_term"]
    value = pv + last["net_income"] * (1 + g) * (1 - g / f["terminal_roe"]) / (ke - g) * df
    residual = f["eq0"] + pv_ri + (last["net_income"] / equity - ke) * equity / (ke - g) * df
    return {
        "value_per_share": value / f["shares"],
        "ke": ke,
        "equity_value_m": value,
        "value_per_share_residual_income": residual / f["shares"],
        "value_per_share_exit_pe": (last["net_income"] * f["exit_pe"] * df + pv) / f["shares"],
        "rows": rows,
    }


def holdco_sotp(i: Mapping[str, Any]) -> dict[str, Any]:
    f = _nums(i)
    carry = f["carry_accrued_gross"] * f["carry_legacy_margin"] * (1 - f["carry_haircut"])
    parts = {
        "asset_management_b": f["bam_fre"] * f["fre_mult"] * f["bn_own"],
        "carry_b": (carry + f["carry_future_net_annual"] * f["carry_future_mult"])
        * (1 - f["carry_tax"]),
        "insurance_b": f["bws_de"] * f["bws_mult"],
        "invested_capital_b": f["ic_listed"] + f["ic_private"] * (1 - f["ic_re_haircut"]),
        "corporate_b": -(f["corp_recourse_debt"] + f["corp_preferred"] + f["corp_overhead_pv"]),
    }
    equity = sum(parts.values())
    return {
        "value_per_share": equity * 1000.0 / f["shares_m"],
        "sotp_equity_b": equity,
        **parts,
        "rows": [{"part": k, "value_b": v} for k, v in parts.items()],
    }


def bank_excess_return(i: Mapping[str, Any]) -> dict[str, Any]:
    f = _nums(i)
    n, ke = int(f["years"]), capm(f)
    book, ea, equity = f["book"], f["earning_assets"], f["equity"]
    rows: list[dict[str, float]] = []
    pv = 0.0
    for t in range(1, n + 1):

        def at(name: str, t: int = t) -> float:
            return _ramp(f[f"{name}_near"], f[f"{name}_term"], t, n)

        new_book = book * (1 + at("g"))
        avg_book, new_ea = (new_book + book) / 2, new_book * f["ea_mult"]
        nii, fees = at("nim") * (new_ea + ea) / 2, at("fee") * avg_book
        ni = (nii - at("cor") * avg_book + fees - at("eff") * (nii + fees)) * (1 - f["tax"])
        new_equity = equity + ni * (1 - at("pay"))
        roe = ni / ((new_equity + equity) / 2)
        pv += (roe - ke) * equity / (1 + ke) ** t
        rows.append(
            {
                "year": t,
                "book": new_book,
                "net_interest_income": nii,
                "net_income": ni,
                "equity": new_equity,
                "roe": roe,
            }
        )
        book, ea, equity = new_book, new_ea, new_equity
    terminal = (rows[-1]["roe"] - ke) * equity / (ke - f["g_terminal"]) / (1 + ke) ** n
    per_share = (f["equity"] + pv + terminal) / f["shares"]
    return {
        "value_per_share": per_share * f["adr_ratio"] * f["fx_to_usd"],
        "value_per_share_reporting": per_share,
        "ke": ke,
        "rows": rows,
    }


# --- scenarios, levers, sensitivity ----------------------------------------------------------


def _add(i: Inputs, keys: tuple[str, ...], delta: float) -> None:
    for key in keys:
        i[key] = float(i[key]) + delta


def shift(engine: str, base: Mapping[str, Any], which: str, d: Mapping[str, float]) -> Inputs:
    """Base inputs moved by one scenario under the legacy lever mapping for its engine."""
    i: Inputs = dict(base)
    if engine == "holdco_sotp":  # legacy: bull drops the haircuts, bear credits no carry or RE
        if which == "bull":
            i |= {"carry_haircut": 0.0, "ic_re_haircut": 0.0}
        else:
            i |= {"carry_accrued_gross": 0.0, "carry_future_net_annual": 0.0, "ic_private": 0.0}
        return i
    gn, gt, mn, mt, em, tg = (float(d.get(k, 0.0)) for k in LEVERS)
    if engine == "fcff":
        names = segments(i)
        _add(i, tuple(f"seg:{s}:near" for s in names), gn)
        _add(i, tuple(f"seg:{s}:term" for s in names), gt)
        _add(i, ("near_op_margin",), mn)
        _add(i, ("terminal_op_margin",), mt)
        _add(i, ("exit_multiple",), em)
        _add(i, ("terminal_growth_g",), tg)
    elif engine == "meli_sotp":
        _add(i, ("comm_g_near", "fpay_g_near", "cbg_near"), gn)
        _add(i, ("comm_g_term", "fpay_g_term", "cbg_term"), gt)
        _add(i, ("comm_margin_near", "fpay_margin_near", "nimal_near"), mn)
        _add(i, ("comm_margin_term", "fpay_margin_term", "nimal_term"), mt)
        i["op_exit_ebitda_mult"] = max(1.0, float(i["op_exit_ebitda_mult"]) + em)
        _add(i, ("credit_g_term", "g_term"), tg)
    elif engine == "platform_fcfe":
        _add(i, ("custg_near", "arpacg_near"), gn)
        _add(i, ("custg_term", "arpacg_term"), gt)
        _add(i, ("gpm_near",), mn)
        _add(i, ("gpm_term",), mt)
        i["terminal_roe"] = float(i["terminal_roe"]) + em / 100.0
        ke = capm(i) if i.get("derive_ke_capm") else float(i["ke"])
        i["g_term"] = min(float(i["g_term"]) + tg, ke - 0.01)
        i["terminal_roe"] = max(float(i["terminal_roe"]), float(i["g_term"]) + 0.01)
    elif engine == "bank_excess_return":
        _add(i, ("g_near",), gn)
        _add(i, ("g_term",), gt)
        _add(i, ("nim_near",), mn)
        _add(i, ("nim_term",), mt)
        _add(i, ("exit_pe",), em)
        _add(i, ("g_terminal",), tg)
    return i


@dataclass(frozen=True)
class Lever:
    """A market-implied input: solve ``x`` so the model value equals the price."""

    key: str
    label: str
    unit: str
    base: Callable[[Inputs], float]
    apply: Callable[[Inputs, float], Inputs]
    bounds: tuple[float, float]
    report: Callable[[Inputs, float], float | None] | None = None


def _set(key: str) -> Callable[[Inputs, float], Inputs]:
    return lambda i, x: {**i, key: x}


def _cagr5(i: Inputs, x: float) -> float | None:
    shifted = shift("fcff", i, "lever", {"growth_near": x})
    base = sum(float(i[f"seg:{s}:base"]) for s in segments(i))
    year5 = fcff(shifted)["rows"][4]["revenue"]
    return (year5 / base) ** 0.2 - 1 if base > 0 and year5 > 0 else None


LEVER_SETS: dict[str, tuple[Lever, ...]] = {
    "fcff": (
        Lever(
            "revenue_cagr_5y",
            "Implied 5-year revenue CAGR",
            "pct",
            lambda i: _cagr5(i, 0.0) or 0.0,
            lambda i, x: shift("fcff", i, "lever", {"growth_near": x}),
            (-0.60, 1.00),
            _cagr5,
        ),
        Lever(
            "exit_multiple",
            "Implied exit multiple",
            "turns",
            lambda i: float(i["exit_multiple"]),
            _set("exit_multiple"),
            (0.5, 75.0),
        ),
    ),
    "meli_sotp": (
        Lever(
            "op_exit_ebitda_mult",
            "Implied operating exit EBITDA multiple",
            "turns",
            lambda i: float(i["op_exit_ebitda_mult"]),
            _set("op_exit_ebitda_mult"),
            (1.0, 75.0),
        ),
    ),
    "platform_fcfe": (
        Lever(
            "joint_growth_shift",
            "Implied joint customer / ARPAC near-growth shift",
            "pct",
            lambda i: 0.0,
            lambda i, x: {
                **i,
                "custg_near": float(i["custg_near"]) + x,
                "arpacg_near": float(i["arpacg_near"]) + x,
            },
            (-0.5, 0.5),
        ),
        Lever(
            "terminal_roe",
            "Implied terminal ROE",
            "pct",
            lambda i: float(i["terminal_roe"]),
            _set("terminal_roe"),
            (0.0, 1.0),
        ),
    ),
    "holdco_sotp": (),
    "bank_excess_return": (),  # legacy drew no reverse for the bank lens
    "onon_economic_fcff": (
        Lever(
            "constant_growth_5y",
            "Implied constant 5-year revenue growth",
            "pct",
            lambda i: math.prod(1 + float(i[f"base_growth_{y}"]) for y in range(1, 6)) ** 0.2 - 1,
            dcf_onon.growth_lever,
            (0.0, 0.30),
        ),
        Lever(
            "ebitda_margin_shift",
            "Implied shift in the five base EBITDA margins",
            "pct",
            lambda i: 0.0,
            dcf_onon.margin_lever,
            (-0.10, 0.05),
        ),
    ),
}
TERMINAL_G = Lever(
    "terminal_growth_g",
    "Implied terminal growth (g)",
    "pct",
    lambda i: float(i["terminal_growth_g"]),
    _set("terminal_growth_g"),
    (-0.05, 0.10),
)


def onon(i: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return dcf_onon.onon(i)
    except ValueError as error:
        raise DcfError(str(error)) from error


def legacy_value(i: Mapping[str, Any]) -> dict[str, Any]:
    """A carried-over legacy run: its stored base, bull and bear values, no model."""
    if not isinstance(i.get("value_per_share"), (int, float)):
        raise DcfError("a carried-over legacy run needs its value_per_share")
    cases = {k: i.get(k) for k in ("bear", "bull")}
    own = {k: float(v) if isinstance(v, (int, float)) else None for k, v in cases.items()}
    return {"value_per_share": float(i["value_per_share"]), "scenarios": own}


ENGINES: dict[str, Callable[[Mapping[str, Any]], dict[str, Any]]] = {
    "fcff": fcff,
    "meli_sotp": meli_sotp,
    "platform_fcfe": platform_fcfe,
    "holdco_sotp": holdco_sotp,
    "bank_excess_return": bank_excess_return,
    "onon_economic_fcff": onon,
    "legacy_value": legacy_value,
}


def _value(engine: str, i: Mapping[str, Any]) -> float | None:
    try:
        got = float(ENGINES[engine](i)["value_per_share"])
    except (DcfError, ZeroDivisionError, OverflowError, ValueError):
        return None
    return got if math.isfinite(got) else None


def solve(engine: str, i: Inputs, lever: Lever, price: float) -> dict[str, Any]:
    """Bisection on a bracketed, monotone lever; an unbracketed price is ``unreachable``."""
    lo, hi = lever.bounds
    if lever.key == "terminal_roe":
        lo = max(float(i["g_term"]) + 0.01, 0.01)
    out: dict[str, Any] = {
        "id": lever.key,
        "label": lever.label,
        "unit": lever.unit,
        "base_value": lever.base(i),
        "implied_value": None,
    }
    v_lo, v_hi = _value(engine, lever.apply(i, lo)), _value(engine, lever.apply(i, hi))
    if v_lo is None or v_hi is None:
        return out | {"status": "unavailable"}
    if not min(v_lo, v_hi) <= price <= max(v_lo, v_hi):
        return out | {"status": "unreachable"}
    rising, mid = v_hi >= v_lo, (lo + hi) / 2
    for _ in range(80):
        mid = (lo + hi) / 2
        v_mid = _value(engine, lever.apply(i, mid))
        if v_mid is None:
            return out | {"status": "unavailable"}
        if abs(v_mid - price) <= 1e-6 * max(abs(price), 1.0):
            break
        lo, hi = (mid, hi) if (v_mid < price) == rising else (lo, mid)
    implied = lever.report(i, mid) if lever.report else mid
    return out | {"implied_value": implied, "status": "solved"}


def residuals(
    engine: str, i: Mapping[str, Any], out: Mapping[str, Any], price: float
) -> list[dict[str, Any]]:
    """Legacy bridge residuals: what the market pays for the contested part."""
    if engine == "meli_sotp":
        implied = price * float(i["shares"]) - float(out["operating_ev_m"]) - float(i["net_cash"])
        return [
            {
                "id": "implied_credit_equity_value",
                "label": "Market-implied credit equity value",
                "unit": "usd_m",
                "base_value": out["credit_equity_value_m"],
                "implied_value": implied,
                "status": "solved",
            }
        ]
    if engine == "holdco_sotp":
        floor = sum(float(out[k]) for k in ("asset_management_b", "insurance_b", "corporate_b"))
        implied = price * float(i["shares_m"]) / 1000.0 - floor - float(i["ic_listed"])
        modeled = float(out["carry_b"]) + float(i["ic_private"]) * (1 - float(i["ic_re_haircut"]))
        return [
            {
                "id": "implied_carry_private_re_value",
                "label": "Market-implied carry + private / real-estate value",
                "unit": "usd_b",
                "base_value": modeled,
                "implied_value": implied,
                "status": "solved",
            }
        ]
    return []


def grid(engine: str, i: Inputs) -> dict[str, Any] | None:
    """Value per share over discount rate +/-1.5% and terminal multiple +/-3 (FCFF only,
    as legacy drew it; other engines show their scenario range)."""
    if engine != "fcff":
        return None
    wacc = fcff_wacc(i)
    steps = (-0.015, -0.01, -0.005, 0.0, 0.005, 0.01, 0.015)
    mults = [float(i["exit_multiple"]) + d for d in (-3, -2, -1, 0, 1, 2, 3)]
    rows = []
    for m in mults:
        row = []
        for d in steps:
            moved = {
                **i,
                "terminal_method": "Exit multiple",
                "exit_multiple": m,
                "wacc_override": wacc + d,
            }
            row.append(_value(engine, moved))
        rows.append(row)
    return {"wacc_axis": [wacc + d for d in steps], "multiple_axis": mults, "values": rows}


MC_SD = {"cagr": 0.012, "margin": 0.015, "wacc": 0.005, "exit": 1.5}  # legacy floors


def monte_carlo(
    i: Inputs, price: float | None, trials: int = 1000, seed: int = 7
) -> dict[str, Any] | None:
    """The legacy workbook's live simulation, run on the full FCFF engine: normal draws on
    revenue growth (a parallel near/terminal shift), terminal margin, WACC and the exit
    multiple, clipped as the sheet clipped them. Seeded, so a stored run reproduces."""
    if i.get("terminal_method") == "Perpetuity":
        return None
    rng, sd = random.Random(seed), {k: float(i.get(f"mc_sd:{k}", v)) for k, v in MC_SD.items()}
    names, wacc = segments(i), fcff_wacc(i)
    values: list[float] = []
    for _ in range(trials):
        g = max(-0.05, rng.gauss(0.0, sd["cagr"]))
        moved: Inputs = {
            **i,
            "wacc_override": min(0.16, max(0.05, rng.gauss(wacc, sd["wacc"]))),
            "terminal_op_margin": max(
                0.02, rng.gauss(float(i["terminal_op_margin"]), sd["margin"])
            ),
            "exit_multiple": min(24.0, max(5.0, rng.gauss(float(i["exit_multiple"]), sd["exit"]))),
        }
        for s in names:
            moved[f"seg:{s}:near"] = float(i[f"seg:{s}:near"]) + g
            moved[f"seg:{s}:term"] = float(i[f"seg:{s}:term"]) + g
        if (v := _value("fcff", moved)) is not None:
            values.append(v)
    if not values:
        return None
    values.sort()

    def pct(p: float) -> float:
        return values[min(len(values) - 1, int(p * len(values)))]

    mean = sum(values) / len(values)
    out: dict[str, Any] = {
        "trials": len(values),
        "seed": seed,
        "sd": sd,
        "mean": mean,
        "median": pct(0.5),
        "sd_value": (sum((v - mean) ** 2 for v in values) / max(1, len(values) - 1)) ** 0.5,
        "percentiles": {str(p): pct(p / 100) for p in (5, 10, 25, 50, 75, 90, 95)},
    }
    if price:
        out |= {
            "p_undervalued": sum(v > price for v in values) / len(values),
            "p_upside_20": sum(v > price * 1.2 for v in values) / len(values),
        }
    return out


def run(engine: str, inputs: Mapping[str, Any], price: float | None = None) -> dict[str, Any]:
    """Value, scenarios, levers and grid for one input set (pure). ``price`` is the market
    price the levers solve to; the inputs' own ``price`` (FCFF WACC weights) is kept."""
    if engine not in ENGINES:
        raise DcfError(f"unknown engine {engine!r}")
    i: Inputs = dict(inputs)
    out = ENGINES[engine](i)
    weights = {k: float(i.get(f"weight:{k}", v)) for k, v in WEIGHTS.items()}
    total = sum(weights.values())
    weights = (
        {k: v / total for k, v in weights.items()}
        if total > 0 and min(weights.values()) >= 0
        else WEIGHTS
    )
    scenarios: dict[str, Any] = {"base": {"value_per_share": out["value_per_share"]}}
    own = cast(dict[str, float | None], out.pop("scenarios", {}))  # an engine's own cases
    scenarios |= {k: {"value_per_share": v} for k, v in own.items() if k != "base"}
    for which, seed in () if own else (("bull", BULL_SEED), ("bear", BEAR_SEED)):
        deltas = {k: float(i.get(f"{which}:{k}", seed[k])) for k in LEVERS}
        scenarios[which] = {
            "value_per_share": _value(engine, shift(engine, i, which, deltas)),
            "deltas": deltas,
        }
    if all(s["value_per_share"] is not None for s in scenarios.values()):
        scenarios["expected"] = sum(weights[k] * scenarios[k]["value_per_share"] for k in WEIGHTS)
    market = price if price is not None else (float(i["price"]) if i.get("price") else None)
    chosen = LEVER_SETS.get(engine, ())
    if engine == "fcff" and i["terminal_method"] == "Perpetuity":
        g_hi = min(0.10, float(out["wacc"]) - 0.0025)
        chosen = (chosen[0], dataclasses.replace(TERMINAL_G, bounds=(-0.05, g_hi)))
    levers = [solve(engine, i, lever, market) for lever in chosen] if market else []
    if market:
        levers += residuals(engine, i, out, market)
    return {
        "engine": engine,
        "inputs": i,
        "outputs": out,
        "scenarios": scenarios,
        "weights": weights,
        "levers": levers,
        "grid": out.pop("grid", None) or grid(engine, i),
        "monte_carlo": monte_carlo(i, market) if engine == "fcff" else None,
    }


# --- storage ---------------------------------------------------------------------------------


def save(
    store: KernelStore,
    ticker: str,
    engine: str,
    inputs: Mapping[str, Any],
    *,
    on: str,
    source: Mapping[str, Any],
    price_cite: str | None = None,
) -> sqlite3.Row:
    """Store one dated run. ``source`` says where the inputs came from (an owner edit, a sheet,
    a legacy run); identical inputs on the same date return the stored run."""
    result = run(engine, inputs)
    body = json.dumps(
        {**result, "source": dict(source), "price_cite": price_cite}, sort_keys=True, default=float
    )
    key = f"dcf:{ticker}:{engine}"
    fresh = json.loads(body)
    for row in store.series(key, start=on, end=on):
        stored = json.loads(row["detail_json"] or "{}")
        if (stored.get("inputs"), stored.get("source")) == (fresh["inputs"], fresh["source"]):
            return row
    row_id = store.add_series(
        [
            {
                "series_key": key,
                "ticker": ticker,
                "kind": "dcf",
                "observed_on": on,
                "period_end": None,
                "value": result["outputs"]["value_per_share"],
                "unit": "per_share",
                "currency": "USD",
                "publisher": PUBLISHER,
                "detail_json": body,
                "captured_at": dt.datetime.now(dt.UTC).isoformat(timespec="microseconds"),
                "supersedes_id": None,
            }
        ]
    )[0]
    return store.series_by_id([row_id])[0]


def latest(store: KernelStore, ticker: str, end: str | None = None) -> sqlite3.Row | None:
    """The newest DCF run of any engine on or before ``end``."""
    keys = store.series_keys(ticker, "dcf")
    rows = [
        r
        for k in keys
        for r in store.series(k, end=end, latest_only=True)
        if r["value"] is not None
    ]
    return max(rows, key=lambda r: (str(r["observed_on"]), int(r["id"]))) if rows else None


def inputs_as_of(row: sqlite3.Row) -> str:
    """The date the run's assumptions were set (a reprice keeps its source's date)."""
    source = cast(dict[str, Any], json.loads(row["detail_json"] or "{}").get("source") or {})
    return str(source.get("inputs_as_of") or row["observed_on"])[:10]


def _apply(inputs: Inputs, changes: Mapping[str, str]) -> Inputs:
    out: Inputs = dict(inputs)
    for key, text in changes.items():
        if key not in out:
            raise DcfError(f"unknown input {key!r}")
        out[key] = text if isinstance(out[key], str) else float(text)
    return out


# Engine defaults for a new FCFF run. Each is an assumption the owner edits, never a fact.
SEED_ASSUMED: Inputs = {
    "seg:Total company:term": 0.03,
    "terminal_capex_da": 1.0,
    "growth_fade_curvature": 2.0,
    "consensus_years": 3,
    "risk_free_rate": 0.045,
    "equity_risk_premium": 0.05,
    "beta": 1.0,
    "country_risk_premium": 0.0,
    "cost_of_debt": 0.06,
    "terminal_method": "Exit multiple",
    "terminal_basis": "EV/EBITDA",
    "exit_multiple": 12.0,
    "terminal_growth_g": 0.025,
}
_SEED_FACTS = {
    "revenue": "fin:revenue",
    "operating_income": "fin:operating_income",
    "da": "fin:depreciation_and_amortization",
    "capex": "fin:capital_expenditure",
    "tax": "fin:income_tax_expense",
    "pretax": "fin:income_before_tax",
    "sbc": "fin:stock_based_compensation",
    "shares": "fin:weighted_avg_shares_diluted",
}
_BALANCE = {
    "cash_m": ("fin:cash_and_equivalents",),
    "total_debt_m": ("fin:long_term_debt", "fin:short_term_debt"),
}


def seed(store: KernelStore, ticker: str, *, on: str) -> tuple[Inputs, dict[str, Any]]:
    """A starting FCFF input set: the latest fiscal year's reported facts and the stored price,
    with ``SEED_ASSUMED`` for the rest. The source names each input's cite or marks it assumed."""
    from kernel import facts  # facts does not import dcf; kept local to this one entry

    quote = store.series(f"price:{ticker}", end=on, latest_only=True)
    if not quote or quote[0]["value"] is None:
        raise DcfError(f"{ticker}: a new DCF needs a stored price (run kernel market first)")
    found = facts.get(store, ticker, [*_SEED_FACTS.values(), *sum(_BALANCE.values(), ())]).facts
    plain = [f for f in found if f.dims == "{}" and f.value is not None]
    annual = sorted(
        {f.period_end for f in plain if f.period_type == "FY" and f.metric_key == "fin:revenue"}
    )
    if not annual:
        raise DcfError(f"{ticker}: no annual reported facts to seed a DCF")
    flows = [f for f in plain if f.period_type == "FY"]
    year = {f.metric_key: f for f in flows if f.period_end == annual[-1]}
    prior = {f.metric_key: f for f in flows if len(annual) > 1 and f.period_end == annual[-2]}
    revenue = year.get(_SEED_FACTS["revenue"])
    if revenue is None or not revenue.value:
        raise DcfError(f"{ticker}: no reported revenue for {annual[-1]}")
    reported = revenue.unit or "USD"
    if reported != str(quote[0]["currency"] or "USD"):
        raise DcfError(f"{ticker}: reported_currency_differs_from_quote; start it from a sheet")
    rev = float(revenue.value)
    price_cite = f"[s:{quote[0]['id']}]"
    cites: dict[str, str] = {"seg:Total company:base": revenue.cite, "price": price_cite}
    fx = market.to_currency(store, 1.0, reported, "USD", on)
    if fx is None:
        raise DcfError(f"{ticker}: no stored {reported}USD rate to seed fx_to_usd")
    cites["fx_to_usd"] = f"[s:{fx[1]}]" if fx[1] is not None else revenue.cite  # its unit

    def outflow(name: str, key: str, default: float) -> float:
        """A cost as a share of revenue (capex is reported negative, so the size is used)."""
        fact = year.get(_SEED_FACTS[name])
        if fact is None or fact.value is None:
            return default
        cites[key] = fact.cite
        return min(1.0, abs(float(fact.value)) / rev)

    before = prior.get(_SEED_FACTS["revenue"])
    if before is not None and before.value:
        growth = min(0.5, max(-0.2, rev / float(before.value) - 1))
        cites["seg:Total company:near"] = f"{revenue.cite} {before.cite}"
    else:
        growth = 0.05
    # The engine subtracts stock compensation itself, so the margin excludes it (legacy
    # redesign contract): GAAP operating income plus stock compensation, signed.
    op, sbc_fact = year.get(_SEED_FACTS["operating_income"]), year.get(_SEED_FACTS["sbc"])
    sbc = outflow("sbc", "near_sbc_pct", 0.0)
    if op is not None and op.value is not None:
        margin = min(0.8, max(-0.5, float(op.value) / rev + sbc))
        cites["near_op_margin"] = " ".join(
            [op.cite, *([sbc_fact.cite] if sbc_fact is not None and sbc else [])]
        )
    else:
        margin = 0.15
    tax, pretax = year.get(_SEED_FACTS["tax"]), year.get(_SEED_FACTS["pretax"])
    if tax and pretax and tax.value is not None and pretax.value and float(pretax.value) > 0:
        tax_rate = min(0.35, max(0.0, float(tax.value) / float(pretax.value)))
        cites["tax_rate"] = f"{tax.cite} {pretax.cite}"
    else:
        tax_rate = 0.21
    shares = year.get(_SEED_FACTS["shares"])
    if shares is None or not shares.value:
        raise DcfError(f"{ticker}: no reported diluted shares for {annual[-1]}")
    cites["diluted_shares_m"] = shares.cite
    sheet = [f for f in plain if f.metric_key in sum(_BALANCE.values(), ())]
    latest_end = max([annual[-1], *(f.period_end for f in sheet)])  # one balance-sheet date
    balance: dict[str, float] = {}
    for key, metrics in _BALANCE.items():
        used = [f for f in sheet if f.metric_key in metrics and f.period_end == latest_end]
        balance[key] = sum(float(f.value or 0) for f in used) / 1e6
        if used:
            cites[key] = " ".join(f.cite for f in used)
    capex = outflow("capex", "capex_y1_m", 0.04) * rev * (1 + growth) / 1e6
    inputs: Inputs = {
        **SEED_ASSUMED,
        "seg:Total company:base": rev / 1e6,
        "seg:Total company:near": growth,
        "near_op_margin": margin,
        "terminal_op_margin": margin,
        "tax_rate": tax_rate,
        "da_ratio": outflow("da", "da_ratio", 0.04),
        "capex_y1_m": capex,
        "near_sbc_pct": sbc,
        "terminal_sbc_pct": sbc,
        "diluted_shares_m": float(shares.value) / 1e6,
        "price": float(quote[0]["value"]),
        "fx_to_usd": fx[0],
        **balance,
    }
    source = {
        "kind": "seeded",
        "facts_period_end": annual[-1],
        "balance_as_of": latest_end,
        "from_facts": cites,
        "assumed": sorted(k for k in inputs if k not in cites),
        "inputs_as_of": on,
    }
    return inputs, {"source": source, "price_cite": price_cite}


def new(
    store: KernelStore,
    ticker: str,
    changes: Mapping[str, str] | None = None,
    *,
    on: str,
    preview: bool = False,
) -> dict[str, Any] | sqlite3.Row:
    """Start an FCFF run for a name with none: seed it, apply owner edits, preview or save."""
    inputs, meta = seed(store, ticker, on=on)
    inputs = _apply(inputs, changes or {})
    if preview:
        return {**run("fcff", inputs), "source": meta["source"]}
    source = {**meta["source"], "edited": sorted(changes or {})}
    return save(store, ticker, "fcff", inputs, on=on, source=source, price_cite=meta["price_cite"])


def edit(
    store: KernelStore, ticker: str, changes: Mapping[str, str], *, on: str, preview: bool = False
) -> dict[str, Any] | sqlite3.Row:
    """The editor: apply owner field edits to the latest run and save (or only preview) it."""
    base = latest(store, ticker)
    if base is None:
        raise DcfError(f"no DCF stored for {ticker}; start one with kernel dcf new")
    detail = json.loads(base["detail_json"])
    if detail["engine"] == "legacy_value":
        raise DcfError(
            f"{ticker}: a carried-over legacy value has no model; start one with kernel dcf new"
        )
    inputs = _apply(dict(detail["inputs"]), changes)
    if preview:
        return run(detail["engine"], inputs)
    return save(
        store,
        ticker,
        detail["engine"],
        inputs,
        on=on,
        source={
            "kind": "owner_edit",
            "edited": sorted(changes),
            "from_run": f"[s:{base['id']}]",
            "inputs_as_of": on,
        },
    )


def refresh(store: KernelStore, ticker: str, *, on: str) -> sqlite3.Row:
    """Reprice the latest run at the latest stored close. Balance-sheet inputs stay as the
    source run recorded them (the run's source says where they came from)."""
    base = latest(store, ticker)
    quote = store.series(f"price:{ticker}", end=on, latest_only=True)
    if base is None or not quote or quote[0]["value"] is None:
        raise DcfError(f"{ticker}: refresh needs a stored DCF and a stored price")
    detail = json.loads(base["detail_json"])
    inputs = {**detail["inputs"], "price": float(quote[0]["value"])}
    return save(
        store,
        ticker,
        detail["engine"],
        inputs,
        on=on,
        price_cite=f"[s:{quote[0]['id']}]",
        source={
            "kind": "price_refresh",
            "from_run": f"[s:{base['id']}]",
            "inputs_from": detail.get("source"),
            "inputs_as_of": inputs_as_of(base),
        },
    )


_DATA = ("price", "fx_to_usd", "cash_m", "total_debt_m", "diluted_shares_m", "da_ratio")


def rebuild(
    store: KernelStore,
    ticker: str,
    changes: Mapping[str, str] | None = None,
    *,
    on: str,
    preview: bool = False,
) -> dict[str, Any] | sqlite3.Row:
    """The full refresh after a print (legacy ``refresh_dcf``): the latest reported facts and
    price replace the run's data inputs, the WACC weights follow the new price, shares and
    debt, and the owner's assumptions stay. Consensus revenue is compared with the first two
    forecast years, never forced. A one-segment run also takes the new reported revenue."""
    base = latest(store, ticker)
    if base is None:
        raise DcfError(f"no DCF stored for {ticker}; start one with kernel dcf new")
    detail = json.loads(base["detail_json"])
    if detail["engine"] != "fcff":
        raise DcfError(f"{ticker}: rebuild covers FCFF runs; reprice a {detail['engine']} run")
    fresh, meta = seed(store, ticker, on=on)
    cites = cast(dict[str, str], meta["source"]["from_facts"])
    old: Inputs = dict(detail["inputs"])
    keys = [k for k in _DATA if k in cites and k in old]
    if segments(old) == ["Total company"]:
        keys.append("seg:Total company:base")
    inputs = _apply({**old, **{k: fresh[k] for k in keys}}, changes or {})
    result = run("fcff", inputs)
    year = int(str(meta["source"]["facts_period_end"])[:4])
    check = []
    for j, row in enumerate(cast(list[dict[str, float]], result["outputs"]["rows"][:2])):
        for k in store.series_keys(ticker, "consensus"):
            if k.startswith(f"consensus:{ticker}:revenue:{year + j + 1}"):
                got = store.series(k, end=on, latest_only=True)
                same = float(inputs.get("fx_to_usd", 1.0)) == 1.0  # a USD reporter: comparable
                if got and got[0]["value"] and same and (got[0]["currency"] or "USD") == "USD":
                    model = row["revenue"] * 1e6
                    check.append(
                        {"year": j + 1, "consensus": f"[s:{got[0]['id']}]", "currency": got[0]["currency"],
                         "model_over_consensus": model / float(got[0]["value"]) - 1}
                    )  # fmt: skip
    source = {
        "kind": "full_refresh",
        "from_run": f"[s:{base['id']}]",
        "refreshed": {k: cites.get(k, cites.get("seg:Total company:base")) for k in keys},
        "kept": sorted(k for k in old if k not in keys),
        "segment_bases_kept": len(segments(old)) > 1,
        "consensus_check": check,
        "facts_period_end": meta["source"]["facts_period_end"],
        "edited": sorted(changes or {}),
        "inputs_as_of": inputs_as_of(base),
    }
    if preview:
        return {**result, "source": source}
    return save(store, ticker, "fcff", inputs, on=on, source=source, price_cite=meta["price_cite"])


# --- sheets ----------------------------------------------------------------------------------

_YELLOW = "FFF2CC"


def export_sheet(row: sqlite3.Row, path: Path) -> Path:
    """An editable workbook: yellow input cells, the projection, the outputs and scenarios.
    ``import_sheet`` reads the Inputs sheet back; the MELI workbook is this sheet for MELI."""
    from openpyxl import Workbook
    from openpyxl.styles import PatternFill

    detail = json.loads(row["detail_json"])
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.title = "Inputs"
    sheet.append(
        [
            "key",
            "value",
            f"{row['ticker']} {detail['engine']} DCF, run s{row['id']}, {row['observed_on']}",
        ]
    )
    refs: dict[str, str] = {}
    for key, value in detail["inputs"].items():
        sheet.append([key, value])
        sheet.cell(sheet.max_row, 2).fill = PatternFill("solid", fgColor=_YELLOW)
        refs[key] = f"Inputs!$B${sheet.max_row}"
    live = _model_sheet(book, detail["inputs"], refs) if detail["engine"] == "fcff" else None
    projection = book.create_sheet("Projection")
    rows = cast(list[dict[str, float]], detail["outputs"].get("rows") or [])
    if rows:
        projection.append(list(rows[0]))
        for item in rows:
            projection.append(list(item.values()))
    outputs = book.create_sheet("Outputs")
    if live:
        outputs.append(["value_per_share_live", f"={live}", "recomputes from Inputs"])
    for key, value in detail["outputs"].items():
        if key != "rows":
            outputs.append([key, value if not isinstance(value, dict) else json.dumps(value)])
    for name, scenario in detail["scenarios"].items():
        outputs.append(
            [
                f"scenario:{name}",
                scenario if isinstance(scenario, float) else scenario.get("value_per_share"),
            ]
        )
    for lever in detail["levers"]:
        outputs.append([f"implied:{lever['id']}", lever.get("implied_value"), lever.get("status")])
    if grid_ := detail.get("grid"):
        cols, rows_ = (
            ("wacc_axis", "multiple_axis") if "wacc_axis" in grid_ else ("rate_axis", "g_axis")
        )
        sens = book.create_sheet("Sensitivity")
        sens.append([f"{rows_} \\ {cols}", *grid_[cols]])
        for head, values in zip(grid_[rows_], grid_["values"], strict=True):
            sens.append([head, *values])
    book.save(path)
    return path


def _model_sheet(book: Any, inputs: Mapping[str, Any], refs: Mapping[str, str]) -> str:
    """The FCFF engine as live formulas over the Inputs cells (``fcff`` line for line), so an
    edited yellow cell revalues the sheet. Returns the value-per-share cell."""
    model = book.create_sheet("Model")
    n, names = YEARS, segments(inputs)
    col = [chr(ord("C") + j) for j in range(n)]  # years 1..n in C..L
    model.append(["line", "scalar", *range(1, n + 1)])

    def ref(key: str) -> str:
        return refs[key]

    def line(label: str, scalar: str | None, cells: list[str] | None = None) -> int:
        model.append([label, scalar, *(cells or [])])
        return int(model.max_row)

    steps = f"({ref('consensus_years')}-1)"
    curve = ref("growth_fade_curvature") if "growth_fade_curvature" in refs else "2"
    seg_rows = []
    for s in names:
        near, term, r = ref(f"seg:{s}:near"), ref(f"seg:{s}:term"), int(model.max_row) + 1
        cells = [
            f"={ref(f'seg:{s}:base') if j == 0 else f'{col[j - 1]}{r}'}"
            f"*(1+{term}+({near}-{term})*(({n - 1 - j})/{n - 1})^{curve})"
            for j in range(n)
        ]
        seg_rows.append(line(f"revenue:{s}", None, cells))
    rev = line("revenue", None, [f"=SUM({c}{seg_rows[0]}:{c}{seg_rows[-1]})" for c in col])
    nm, tm = ref("near_op_margin"), ref("terminal_op_margin")
    margin = line(
        "op_margin",
        None,
        [f"={nm}+({tm}-{nm})*IF({steps}>0,MIN(1,{j}/MAX({steps},1E-9)),1)" for j in range(n)],
    )
    ebit = line("ebit", None, [f"={c}{rev}*{c}{margin}" for c in col])
    da = line("da", None, [f"={c}{rev}*{ref('da_ratio')}" for c in col])
    c0 = line("capex_da_y1", f"={ref('capex_y1_m')}/IF(C{da}=0,1,C{da})")
    tcd = ref("terminal_capex_da")
    capex = line(
        "capex",
        None,
        [f"={c}{da}*($B${c0}+({tcd}-$B${c0})*{j}/{n - 1})" for j, c in enumerate(col)],
    )
    tax = ref("tax_rate")
    nsbc = ref("near_sbc_pct") if "near_sbc_pct" in refs else "0"
    tsbc = ref("terminal_sbc_pct") if "terminal_sbc_pct" in refs else "0"
    sbc = line(
        "sbc",
        None,
        [f"=({nsbc}+({tsbc}-{nsbc})*{j}/{n - 1})*{c}{rev}*(1-{tax})" for j, c in enumerate(col)],
    )
    base = "+".join(ref(f"seg:{s}:base") for s in names)
    fcf = line(
        "fcf",
        None,
        [
            f"={c}{ebit}*(1-{tax})+{c}{da}-{c}{capex}-({c}{rev}-{f'({base})' if j == 0 else f'{col[j - 1]}{rev}'})*{NWC_PCT}-{c}{sbc}"
            for j, c in enumerate(col)
        ],
    )
    cap = f"({ref('price')}*{ref('diluted_shares_m')})"
    debt, rf, erp = ref("total_debt_m"), ref("risk_free_rate"), ref("equity_risk_premium")
    crp = f"+{ref('country_risk_premium')}" if "country_risk_premium" in refs else ""
    w = line("equity_weight", f"=IF({cap}+{debt}>0,{cap}/({cap}+{debt}),1)")
    ke = f"({rf}+{ref('beta')}*{erp}{crp})"
    wacc_f = f"$B${w}*{ke}+(1-$B${w})*{ref('cost_of_debt')}*(1-{tax})"
    if "wacc_override" in refs:
        wacc_f = f"IF({ref('wacc_override')}<>0,{ref('wacc_override')},{wacc_f})"
    wacc = line("wacc", f"={wacc_f}")
    disc = line("pv_fcf", None, [f"={c}{fcf}/(1+$B${wacc})^{j + 1}" for j, c in enumerate(col)])
    last, g = col[-1], ref("terminal_growth_g")
    basis = ref("terminal_basis")
    metric = (
        f'IF({basis}="EV/EBITDA",{last}{ebit}-{tsbc}*{last}{rev}+{last}{da},'
        f'IF({basis}="EV/Sales",{last}{rev},IF({basis}="EV/EBIT",{last}{ebit},{last}{fcf})))'
    )
    tv = line(
        "terminal_value",
        f'=IF({ref("terminal_method")}="Perpetuity",{last}{fcf}*(1+{g})/($B${wacc}-{g}),'
        f"{metric}*{ref('exit_multiple')})",
    )
    pv_tv = line("pv_terminal", f"=$B${tv}/(1+$B${wacc})^{n}")
    equity = line(
        "equity_value_m",
        f"=SUM(C{disc}:{last}{disc})+$B${pv_tv}+{ref('cash_m')}-{ref('total_debt_m')}",
    )
    fx = ref("fx_to_usd") if "fx_to_usd" in refs else "1"
    vps = line("value_per_share", f"=$B${equity}/{ref('diluted_shares_m')}*{fx}")
    return f"Model!$B${vps}"


def import_sheet(store: KernelStore, ticker: str, path: Path, *, on: str) -> sqlite3.Row:
    """Read an exported workbook's Inputs back (the owner edits yellow cells) and save a run."""
    from openpyxl import load_workbook

    book = load_workbook(path, data_only=True)
    sheet = book["Inputs"]
    header = str(sheet.cell(1, 3).value or "")
    engine = next((e for e in ENGINES if f" {e} DCF" in header), None)
    if engine is None:
        raise DcfError("not a kernel DCF sheet: the Inputs header names no engine")
    inputs: Inputs = {}
    for key, value, *_ in sheet.iter_rows(min_row=2, values_only=True):
        if key is not None:
            text = isinstance(value, str) or value is None  # None: a carried value not recorded
            inputs[str(key)] = value if text else float(cast(float, value))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return save(
        store,
        ticker,
        engine,
        inputs,
        on=on,
        source={"kind": "sheet_import", "path": path.name, "sha256": digest, "inputs_as_of": on},
    )


def as_dict(row: sqlite3.Row) -> dict[str, Any]:
    detail = json.loads(row["detail_json"])
    return {
        "cite": f"[s:{row['id']}]",
        "ticker": row["ticker"],
        "observed_on": row["observed_on"],
        "value_per_share": row["value"],
        **{k: detail[k] for k in ("engine", "scenarios", "weights", "levers", "source")},
    }
