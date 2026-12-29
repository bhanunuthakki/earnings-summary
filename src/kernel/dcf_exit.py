"""``dcf_exit``: exact-date paid-out Exit IRR and exit multiples at Year 5 and Year 10.

Owner decision (Option B, ``paid_out``):
- Constant diluted share count (SBC is already expensed in ``owner_ufcf``).
- Post-balance-date unlevered FCF plus after-tax interest on opening cash and opening debt is
  distributed each year (no interest earned on distributed cash, no buyback-price dependence).
- Exit equity uses opening net cash (``cash_m + strategic_investments_m - total_debt_m``) plus
  ``exit_multiple * EBITDA`` at horizon ``N``.
- Year-5 and Year-10 exit multiples are LLM- or owner-picked inputs grounded in market comps,
  current multiples, and expected business prospects at each horizon.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from kernel.dcf_archetypes import DAYS, YEARS, yearly
from kernel.dcf_terminal import RONIC, implied_growth

HORIZONS: tuple[tuple[int, str], ...] = ((5, "exit_multiple_y5"), (10, "exit_multiple"))
CREDIT_CASH = "ytd:credit_cash_m"

# Dense grid across [-0.99, 10.0] to isolate unique roots even when intermediate cash flows dip negative.
_XIRR_GRID: tuple[float, ...] = tuple(
    sorted(
        {
            *(-0.99 + 0.99 * i / 100 for i in range(100)),
            *(0.0 + 1.0 * i / 100 for i in range(100)),
            *(1.0 + 9.0 * i / 100 for i in range(101)),
        }
    )
)


def xirr(flows: Sequence[tuple[float, float]]) -> float | None:
    """Annualized rate of return for ``(years_from_valuation_date, amount)`` cash flows.

    Requires a negative initial outflow and a unique real root in ``[-0.99, 10.0]``.
    Handles heavy-investment growth streams (with temporary negative intermediate cash flows)
    when NPV crosses zero exactly once, while returning ``None`` when no root exists or
    multiple roots exist in the interval.
    """
    ordered = [(t, a) for t, a in sorted(flows, key=lambda item: item[0]) if a != 0.0]
    if not ordered or ordered[0][1] >= 0.0:
        return None
    scale = max(abs(a) for _, a in ordered)

    def npv(rate: float) -> float:
        return sum(a / (1.0 + rate) ** t for t, a in ordered)

    vals = [npv(r) for r in _XIRR_GRID]
    eps = 1e-12 * scale
    brackets: list[tuple[float, float]] = []
    for idx in range(len(_XIRR_GRID) - 1):
        r0, r1 = _XIRR_GRID[idx], _XIRR_GRID[idx + 1]
        v0, v1 = vals[idx], vals[idx + 1]
        if abs(v0) <= eps:
            if not brackets or brackets[-1][1] < r0:
                brackets.append((r0, r0))
            continue
        if (v0 > 0.0 and v1 < 0.0) or (v0 < 0.0 and v1 > 0.0):
            brackets.append((r0, r1))
    if abs(vals[-1]) <= eps and (not brackets or brackets[-1][1] < _XIRR_GRID[-1]):
        brackets.append((_XIRR_GRID[-1], _XIRR_GRID[-1]))
    if len(brackets) != 1:
        return None

    low, high = brackets[0]
    if low == high:
        return low
    v_low = npv(low)
    for _ in range(100):
        mid = (low + high) / 2.0
        v_mid = npv(mid)
        if abs(v_mid) <= eps:
            return mid
        if (v_low > 0.0 and v_mid > 0.0) or (v_low < 0.0 and v_mid < 0.0):
            low, v_low = mid, v_mid
        else:
            high = mid
    return (low + high) / 2.0


def _reported_ufcf(f: Mapping[str, Any]) -> float:
    levered = (
        float(f.get("ytd:operating_cash_flow_m", 0.0))
        - float(f.get("ytd:capex_m", 0.0))
        - float(f.get("ytd:sbc_m", 0.0))
        + float(f.get(CREDIT_CASH, 0.0))
    )
    interest = float(f.get("ytd:interest_income_m", 0.0)) - float(
        f.get("ytd:interest_expense_m", 0.0)
    )
    return levered - interest * (1.0 - float(yearly(f, "tax_rate", 1)))


def _discount_times(f: Mapping[str, Any]) -> list[float]:
    left = float(f["fiscal_year_end"]) - float(f["valuation_date"])
    middle = (float(f["balance_date"]) + float(f["fiscal_year_end"])) / 2.0 - float(
        f["valuation_date"]
    )
    return [max(middle / DAYS, 0.0), *(k - 0.5 + left / DAYS for k in range(1, YEARS))]


def paid_out(
    f: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    case: str,
    wacc: float,
) -> dict[str, dict[str, Any]]:
    """Compute Option B (``paid_out``) Exit IRR and exit multiples for each configured horizon."""
    traded = float(f.get("adr_ratio", 1.0)) * float(f.get("fx_to_usd", 1.0))
    local_price = float(f["price"]) / traded
    shares = float(f["diluted_shares_m"])
    purchase = -local_price * shares
    cash = float(f["cash_m"])
    strategic = float(f.get("strategic_investments_m", 0.0))
    debt = float(f["total_debt_m"])
    cost_of_debt = float(f.get("cost_of_debt", 0.0))
    tax_keep = 1.0 - float(f["long_run_tax_rate"])
    ronic = float(f.get("ronic", RONIC))
    times = _discount_times(f)
    left_days = float(f["fiscal_year_end"]) - float(f["valuation_date"])
    first_share = (float(f["fiscal_year_end"]) - float(f["balance_date"])) / DAYS
    reported_ufcf = _reported_ufcf(f)

    payouts: list[float] = []
    for k, row in enumerate(rows):
        y = k + 1
        ufcf = float(row["owner_ufcf"]) - (reported_ufcf if y == 1 else 0.0)
        s = first_share if y == 1 else 1.0
        cash_yield = float(yearly(f, "cash_yield", y))
        interest = s * (cash * cash_yield - debt * cost_of_debt) * tax_keep
        payouts.append(ufcf + interest)

    out: dict[str, dict[str, Any]] = {}
    for horizon, key in HORIZONS:
        raw_mult = f.get(f"{case}:{key}")
        if raw_mult is None or horizon > len(rows):
            continue
        multiple = float(raw_mult)
        row = rows[horizon - 1]
        ebitda = float(row["ebitda"])
        revenue = float(row["revenue"])
        ufcf_n = float(row["owner_ufcf"])
        nopat_n = float(row["profit"]) * tax_keep
        holding_years = left_days / DAYS + (horizon - 1)
        ev = multiple * ebitda
        exit_equity = ev + cash + strategic - debt
        ev_sales = ev / revenue if revenue > 0.0 else None
        ev_ufcf = ev / ufcf_n if ufcf_n > 0.0 else None
        imp_g = implied_growth(ev, nopat_n, wacc, ronic)
        flows: list[tuple[float, float]] = [
            (0.0, purchase),
            *((times[k], payouts[k]) for k in range(horizon)),
            (holding_years, exit_equity),
        ]
        irr: float | None
        reason: str | None
        if ebitda <= 0.0:
            irr, reason = None, "non_positive_ebitda"
        elif exit_equity <= 0.0:
            irr, reason = None, "non_positive_exit_equity"
        else:
            irr = xirr(flows)
            reason = None if irr is not None else "non_unique_or_unbounded_irr"
        moic = (
            (sum(payouts[:horizon]) + exit_equity) / abs(purchase)
            if ebitda > 0.0 and exit_equity > 0.0 and purchase < 0.0
            else None
        )
        out[str(horizon)] = {
            "horizon": horizon,
            "holding_years": holding_years,
            "cash_basis": "paid_out",
            "shares_basis": "constant",
            "exit_multiple": multiple,
            "exit_ev_m": ev,
            "exit_equity_m": exit_equity,
            "exit_ev_sales": ev_sales,
            "exit_ev_ufcf": ev_ufcf,
            "implied_g": imp_g,
            "irr": irr,
            "irr_reason": reason,
            "moic": moic,
            "flows": [[round(t, 6), round(a, 6)] for t, a in flows],
        }
    return out
