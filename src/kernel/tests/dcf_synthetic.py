"""A synthetic FCFF input set (no real issuer or owner assumptions) for DCF tests in CI.

Legacy parity runs on real runs from a private fixture outside the tree
(``$KERNEL_DCF_PARITY``, default ``.tmp/kernel-k7/dcf_parity.json``); the public tree never
holds the owner's model inputs.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

FCFF: dict[str, Any] = {
    "seg:Core:base": 10_000.0,
    "seg:Core:near": 0.12,
    "seg:Core:term": 0.04,
    "seg:New:base": 2_000.0,
    "seg:New:near": 0.30,
    "seg:New:term": 0.06,
    "near_op_margin": 0.20,
    "terminal_op_margin": 0.28,
    "tax_rate": 0.21,
    "da_ratio": 0.04,
    "capex_y1_m": 500.0,
    "terminal_capex_da": 1.0,
    "near_sbc_pct": 0.02,
    "terminal_sbc_pct": 0.01,
    "growth_fade_curvature": 2.0,
    "consensus_years": 3,
    "risk_free_rate": 0.04,
    "equity_risk_premium": 0.05,
    "beta": 1.1,
    "country_risk_premium": 0.0,
    "cost_of_debt": 0.05,
    "total_debt_m": 3_000.0,
    "cash_m": 2_000.0,
    "diluted_shares_m": 500.0,
    "price": 60.0,
    "fx_to_usd": 1.0,
    "terminal_method": "Exit multiple",
    "terminal_basis": "EV/EBITDA",
    "exit_multiple": 14.0,
    "terminal_growth_g": 0.03,
}


def _onon() -> dict[str, Any]:
    """A synthetic ``onon_economic_fcff`` input set (made-up numbers, no real issuer)."""
    out: dict[str, Any] = {
        "shares": 300.0,
        "cash": 1_000.0,
        "financial_debt": 100.0,
        "lease_liabilities": 500.0,
        "price": 40.0,
        "chf_per_usd": 0.9,
        "revenue_anchor_chf_m": 3_000.0,
        "wacc": 0.10,
        "valuation_date_ordinal": float(dt.date(2026, 6, 30).toordinal()),
        "forecast_start_year": 2027.0,
        "guidance_revenue_low_chf_m": 2_900.0,
        "guidance_revenue_high_chf_m": 3_100.0,
        "guidance_ebitda_margin_low": 0.18,
        "guidance_ebitda_margin_high": 0.20,
    }
    cases = {
        "bear": (0.08, 0.17, (0.02, 0.03, 0.02, 0.03, 0.05, 0.22, 12.0, 0.02)),
        "base": (0.14, 0.20, (0.02, 0.03, 0.02, 0.03, 0.05, 0.21, 18.0, 0.03)),
        "bull": (0.20, 0.23, (0.02, 0.03, 0.02, 0.03, 0.05, 0.20, 22.0, 0.035)),
    }
    keys = ("sbc", "rent", "nonlease_da", "capex", "incremental_nwc", "tax")
    keys += ("terminal_fcf_multiple", "terminal_g")
    for name, (growth, margin, scalars) in cases.items():
        for year in range(1, 6):
            out[f"{name}_growth_{year}"] = growth - 0.01 * (year - 1)
            out[f"{name}_ebitda_margin_{year}"] = margin + 0.005 * (year - 1)
        out |= {f"{name}_{k}": v for k, v in zip(keys, scalars, strict=True)}
    return out


ONON: dict[str, Any] = _onon()
