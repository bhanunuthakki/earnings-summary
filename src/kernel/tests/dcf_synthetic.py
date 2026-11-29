"""A synthetic FCFF input set (no real issuer or owner assumptions) for DCF tests in CI.

Legacy parity runs on real runs from a private fixture outside the tree
(``$KERNEL_DCF_PARITY``, default ``.tmp/kernel-k7/dcf_parity.json``); the public tree never
holds the owner's model inputs.
"""

from __future__ import annotations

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
