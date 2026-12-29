"""``dcf_changes``: why a DCF run's value differs from the run before it.

``bridge`` starts from the earlier run's inputs and puts the new ones in place group by group,
always in the order of ``STEPS``, and values the model after each group. The effect of a group is
the move it makes, so the steps add up to the whole change with nothing left over. The order sets
the size of a step where two groups work on each other; it is fixed so runs can be compared.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
import textwrap
from collections.abc import Iterable, Mapping
from typing import Any, cast

from kernel import dcf, dcf_drivers
from kernel.dcf_archetypes import SLOTS

ENGINE_STEP = "Model or calculation rule"
_CASE = re.compile(r"^(?:bear|base|bull)[:_]")
_LEVER_GROUPS = {  # of a driver model
    "gross_margin": 4,
    "operating_expenses": 4,
    "stock_compensation": 4,
    "credit_losses": 4,
    "inventory": 5,
    "capital_expenditure": 5,
    "deferred_revenue": 5,
    "exit_multiple": 6,
}
# Each step with the inputs it moves, by name and without the case; the first that fits counts.
STEPS: tuple[tuple[str, str], ...] = (
    (
        "Reported period and opening balances",
        r"open:(?!credit_allowance_m$).*|ytd:.*|seg:.*:base|valuation_date.*|balance_date|fiscal_year_end|"
        r"forecast_start_year|first_year_diluted_m|(?:rest|fixed)_interest.*|guidance_.*|"
        r"revenue_anchor_chf_m|\w+_rev0|cb0|cust0|arpac0|eq0|book|earning_assets|equity|"
        r"carry_accrued_gross|bam_fre|bws_de|ic_listed|ic_private|\w+_cp",
    ),
    (
        "Price, exchange rate and discount rate",
        r"price|fx_to_usd|chf_per_usd|risk_free_rate|beta(?:_\w+)?|equity_risk_premium|"
        r"country_risk_premium|cost_of_debt|wacc|ke|credit_ke|derive_\w+",
    ),
    (
        "Cash, debt and shares",
        r"cash(?:_m|_yield)?|total_debt_m|(?:basic|diluted)_shares_m|shares(?:_m)?|adr_ratio|"
        r"strategic_investments_m|financial_debt|lease_liabilities|net_cash|net_corp_debt|"
        r"corp_(?:recourse_debt|preferred)|floating_debt.*|buyback_.*|bn_own",
    ),
    (
        "Revenue drivers",
        r"seg:.*|growth\w*|consensus_years|(?:comm|fpay)_g_\w+|(?:cbg|custg|arpacg)_\w+|activity|"
        r"ea_mult|g_near|acv_to_revenue|(?:services|other_revenue)_pct|acquired_acv_pct|carry_future_net_annual",
    ),
    (
        "Margins and stock compensation",
        r"\w*margin\w*|\w*sbc\w*|one_off_pct|amortization_m|commission_pct|rent|nimal_\w+|"
        r"(?:gpm|opex|nim|fee|cor|eff)_(?:near|term)|credit_opex_ratio|corp_(?:cost|growth)|"
        r"corp_overhead_pv|carry_haircut|ic_re_haircut",
    ),
    (
        "Investment, tax and working capital",
        r"\w*tax\w*|\w*capex\w*|da_\w+|depreciation\w*|nonlease_da|nwc_pct|incremental_nwc|"
        r"(?:receivables|inventory|payables|deferred_revenue|other_operating)_pct|"
        r"credit_(?:fund|allowance_pct)\w*|open:credit_allowance_m|acquired_deferred_revenue_m|cap_ratio|pay_\w+",
    ),
    (
        "End value and case weights",
        r"exit_\w+|terminal_\w+|op_exit_ebitda_mult|credit_(?:g_term|terminal_roe)|g_term\w*|"
        r"long_run_g|ronic|fade_years|\w+_mult|weight:.*|mc_sd:.*",
    ),
    (ENGINE_STEP, r".*"),
)
_WHY = 128  # characters; the notes column shows one line


def step_of(engine: str, key: str) -> int:
    """The step of an input: its place in ``STEPS``."""
    if lever := dcf_drivers.lever_of(engine, key):
        return _LEVER_GROUPS.get(lever.group, 3)
    if engine == "bank_excess_return" and key == "g_term":  # there it is the growth of the book
        return 3
    name = key if key.startswith("weight:") else _CASE.sub("", key)
    name = re.sub(r":\d+$|_[1-5]$", "", name)  # the year of a yearly input
    return next(n for n, (_, keys) in enumerate(STEPS) if re.fullmatch(keys, name))


# --- inputs in words -------------------------------------------------------------------------

_PATHS: dict[str, tuple[str, str]] = {
    "acquired_acv_pct": ("Acquired contracts, share of opening contract value", "p"),
    "acv_to_revenue": ("Subscription revenue per unit of average contract value", "p"),
    "services_pct": ("Services revenue, share of subscription revenue", "p"),
    "services_gross_margin": ("Services gross margin", "p"),
    "other_revenue_pct": ("Other revenue, share of segment revenue", "p"),
    "credit_funded_share": ("Credit book, share funded by others", "p"),
    "credit_funding_cost": ("Interest rate on that funding", "p2"),
    "credit_allowance_pct": ("Credit loss allowance, share of gross loans", "p"),
    "depreciation_rate": ("Depreciation, share of opening property and equipment", "p"),
    "depreciation_in_costs_pct": ("Depreciation in the cost ratios, share of revenue", "p"),
    "one_off_pct": ("One-off costs, share of revenue", "p"),
    "amortization_m": ("Amortization of acquired intangibles", "n"),
    "tax_rate": ("Tax rate on operating income", "p"),
    "deferred_tax_share": ("Share of tax that is deferred", "p"),
    "receivables_pct": ("Receivables, share of revenue", "p"),
    "inventory_pct": ("Inventory, share of revenue", "p"),
    "deferred_revenue_pct": ("Deferred revenue, share of revenue", "p"),
    "payables_pct": ("Payables, share of revenue", "p"),
    "acquired_deferred_revenue_m": ("Deferred revenue that came with acquisitions", "n"),
    "commission_pct": ("Commissions paid ahead, share of contract value added", "p"),
    "other_operating_pct": ("Other operating cash flow, share of revenue", "p"),
    "floating_debt_rate": ("Interest rate on floating-rate debt", "p2"),
    "floating_debt_repaid_m": ("Floating-rate debt repaid", "n"),
    "cash_yield": ("Yield on cash and investments", "p2"),
    "buyback_share": ("Buybacks, share of owner free cash flow", "p"),
    "non_gaap_tax_rate": ("Tax rate on non-GAAP earnings", "p"),
}
_OPENING: tuple[tuple[str, str], ...] = (
    ("open:core_acv_m", "Core contract value"),
    ("open:overlay_acv_m", "Overlay contract value"),
    ("open:other_revenue_m", "Other revenue"),
    ("open:overlay_revenue_m", "Payments and credit revenue"),
    ("open:payment_volume_m", "Payment volume"),
    ("open:credit_book_m", "Credit book"),
    ("open:credit_allowance_m", "Credit loss allowance"),
    ("open:revenue_m", "Revenue"),
    ("open:deferred_revenue_m", "Deferred revenue"),
    ("open:receivables_m", "Receivables"),
    ("open:inventory_m", "Inventory"),
    ("open:payables_m", "Payables"),
    ("open:ppe_m", "Property and equipment"),
    ("open:floating_debt_m", "Floating-rate debt"),
    ("fixed_interest_m", "Yearly interest on fixed-rate notes"),
)
_NAMED = {
    "ytd:quarters": "Quarters of the year already reported",
    "ytd:operating_cash_flow_m": "Operating cash flow, reported part",
    "ytd:capex_m": "Capital expenditure, reported part",
    "ytd:sbc_m": "Stock compensation, reported part",
    dcf_drivers.CREDIT_CASH: "Cash from the credit book's own funding, reported part",
    dcf_drivers.CREDIT_PROVISION_ADDBACK: "Credit provision add-back in reported operating cash flow",
    "ytd:interest_income_m": "Interest income, reported part",
    "ytd:interest_expense_m": "Interest expense, reported part",
    "rest_interest_expense_m": "Interest expense, rest of the year",
    "first_year_diluted_m": "Diluted shares, average of the first year (millions)",
    "risk_free_rate": "Treasury yield",
    "total_debt_m": "Funded debt",
    "cash_m": "Cash and investments",
    "fx_to_usd": "US$ per unit of reporting currency",
    "long_run_g": "Long-run growth",
    "ronic": "Return on new capital",
    "overlay": "Overlay product",
}


def _lower(words: str) -> str:
    return words[:1].lower() + words[1:] if words[1:2].islower() else words


def _opening_names(ticker: str) -> dict[str, str]:
    spec = dcf_drivers.load_spec(ticker)
    held = {v.key: v for v in spec.segments} if spec else {}
    out = dict(_OPENING)
    for slot in SLOTS:
        v = held.get(slot) or dcf_drivers.Segment(
            slot, f"Segment {slot[-1].upper()}", "Units (millions)", "Price"
        )
        out[f"open:{slot}_units_m"] = f"{v.label}: {_lower(v.units or 'Units')}"
        out[f"open:{slot}_volume_m"] = f"{v.label}: gross volume"
        out[f"open:{slot}_revenue_m"] = f"{v.label}: revenue"
    return out


_SHARE = re.compile(
    r"rate|cost_of_debt|(?:cap|da|opex)_ratio|premium|pct|margin|growth(?!_fade)|"
    r"(?<!deferred_)tax|(?:^|_)(?:g|ke|wacc)(?:_|$)|weight|ronic|sbc|haircut|_own|roe|(?:nim|fee|cor|eff|pay|gpm|opex|nimal|cbg|custg|arpacg)_"
)


def words(ticker: str, engine: str, key: str, inputs: Mapping[str, Any]) -> str:
    """An input as a reader knows it: its name, case and year."""
    case, _, rest = key.partition(":")
    case = case if case in dcf_drivers.CASES and rest else ""
    if engine not in dcf_drivers.ENGINES:
        return _plain(key)
    if lever := dcf_drivers.lever_of(engine, key):
        spec = dcf_drivers.load_spec(ticker)
        label = next((v.label for v in spec.levers if v.key == lever.key), "") if spec else ""
        name, year = label or _plain(lever.key), key.rpartition(":y")[2] if ":y" in key else ""
    else:
        name, _, year = (rest or key if case else key).rpartition(":")
        name, year = (name, year) if year.isdecimal() else (rest if case else key, "")
        named = _NAMED | _opening_names(ticker)
        name = _PATHS[name][0] if name in _PATHS else named.get(name) or _plain(name)
    end = inputs.get("fiscal_year_end")
    when = f"FY{dt.date.fromordinal(int(end)).year + int(year) - 1}E" if year and end else ""
    return ", ".join(x for x in (name, f"{case} case" if case else "", when) if x)


def _plain(key: str) -> str:
    text = re.sub(r"_(?:m|b)$", "", key).replace("_", " ").replace(":", ", ")
    return text[:1].upper() + text[1:]


def figure(engine: str, key: str, value: Any) -> str:
    """An input's value in the unit a reader expects."""
    if value is None:
        return "not stated"
    if not isinstance(value, int | float) or isinstance(value, bool):
        return str(value)
    if key in ("valuation_date", "balance_date", "fiscal_year_end", "valuation_date_ordinal"):
        return dt.date.fromordinal(int(value)).isoformat()
    if lever := dcf_drivers.lever_of(engine, key):
        return f"{value:.1%}" if lever.unit == "pct" else f"{value:.4g}"
    fmt = _PATHS.get(key.partition(":")[0], ("", ""))[1]
    if fmt.startswith("p") or (not fmt and abs(value) < 2 and _SHARE.search(key)):
        return f"{value:.2%}"
    return f"{value:,.0f}" if abs(value) >= 100 else f"{value:.4g}"


# --- the steps -------------------------------------------------------------------------------


class _Run:
    def __init__(self, row: sqlite3.Row | Mapping[str, Any]) -> None:
        self.detail = cast(dict[str, Any], json.loads(row["detail_json"]))
        self.engine = str(self.detail["engine"])
        self.inputs = cast(dict[str, Any], self.detail["inputs"])
        self.source = cast(dict[str, Any], self.detail.get("source") or {})
        self.overrides = cast(list[dict[str, Any]], self.source.get("overrides") or [])
        self.value = float(row["value"])


def bridge(
    old_run: sqlite3.Row | Mapping[str, Any], new_run: sqlite3.Row | Mapping[str, Any]
) -> dict[str, Any]:
    """The steps from a stored run's value to a newer one's (``detail_json.changes``). A group
    the model cannot be valued without joins the next, and an earlier run made under another rule
    leaves its difference to the last step."""
    old, new = _Run(old_run), _Run(new_run)
    out: dict[str, Any] = {
        "from_on": str(old_run["observed_on"])[:10],
        "from_run": f"[s:{old_run['id']}]",
        "before": old.value,
        "after": new.value,
    }
    if old.engine != new.engine:
        why = f"The model type changed from {_title(old.engine)} to {_title(new.engine)}"
        return out | {"steps": [_step([len(STEPS) - 1], new.value - old.value, why, ())]}

    ticker = str(old_run["ticker"])
    moved: dict[int, list[str]] = {}
    for key in sorted(old.inputs.keys() | new.inputs.keys()):
        if old.inputs.get(key) != new.inputs.get(key):
            moved.setdefault(step_of(new.engine, key), []).append(key)
    start = _valued(old.engine, old.inputs)
    here, state = old.value if start is None else start, dict(old.inputs)
    ruled = here - old.value  # today's rules on the earlier run's own inputs
    waiting, keys = list[int](), list[str]()
    steps: list[dict[str, Any]] = []
    last = len(STEPS) - 1
    for n in range(last):
        if n not in moved:
            continue
        state = {k: v for k, v in state.items() if k not in moved[n] or k in new.inputs}
        state |= {k: new.inputs[k] for k in moved[n] if k in new.inputs}
        waiting, keys = [*waiting, n], [*keys, *moved[n]]
        value = _valued(new.engine, state)
        if value is not None:
            why = _why(ticker, old, new, keys, value - here)
            steps.append(_step(waiting, value - here, why, keys))
            here, waiting, keys = value, [], []
    keys += moved.get(last, [])
    rest = new.value - here + ruled
    if keys or abs(rest) > 1e-9 * max(1.0, abs(new.value)):
        rules = _rules(old, new) if abs(ruled) > 1e-9 * max(1.0, abs(old.value)) else ""
        named = _why(ticker, old, new, keys, rest) if keys else ""
        why = "; ".join(x for x in (named, rules) if x) or "The model works the inputs out anew"
        steps.append(
            _step([*waiting, last] if last in moved or ruled else waiting, rest, why, keys)
        )
    return out | {"steps": steps}


def _valued(engine: str, inputs: Mapping[str, Any]) -> float | None:
    try:
        return dcf.value_of(engine, inputs)
    except (KeyError, ValueError):  # a group is incomplete until its other inputs arrive
        return None


def _step(groups: Iterable[int], effect: float, why: str, keys: Iterable[str]) -> dict[str, Any]:
    names = [STEPS[n][0] for n in groups] or [ENGINE_STEP]
    label = names[0] if len(names) == 1 else "Several groups of inputs together"
    return {"label": label, "effect": effect, "why": why, "inputs": list(keys)}


TITLES = {
    "driver:acv": "Contract value drivers to owner free cash flow",
    "driver:capacity_capex": "Segments on one capital base to owner free cash flow",
    "driver:take_rate": "Gross volume and take rate to owner free cash flow",
    "driver:wafer": "Wafers and price to owner free cash flow",
    "driver:units_dtc": "Sales channels and inventory to owner free cash flow",
    "fcff": "Free cash flow to the firm after stock compensation",
    "meli_sotp": "Commerce and payments with a credit book",
    "platform_fcfe": "Customers and revenue per customer to free cash flow to equity",
    "holdco_sotp": "Net asset value of a holding company",
    "bank_excess_return": "Excess return on the equity of a bank",
    "fintech_sotp": "Sum of the parts of a lender",
    "onon_economic_fcff": "Five-year economic free cash flow",
    "legacy_value": "Carried value without a model",
}


def _title(engine: str) -> str:
    return TITLES.get(engine, engine.replace("_", " ")).lower()


def _rules(old: _Run, new: _Run) -> str:
    was, now = (int(r.detail.get("rules") or 1) for r in (old, new))
    said = "; ".join(dcf.RULES[n] for n in range(was + 1, now + 1) if n in dcf.RULES)
    text = "The calculation rules or the model's code changed after the earlier run"
    return f"{text}: {said}" if said else text


def _why(ticker: str, old: _Run, new: _Run, keys: list[str], effect: float) -> str:
    """The inputs that moved, the owner's first, from what to what, and where they come from."""
    fresh = {str(x["key"]): x for x in new.overrides if x not in old.overrides}
    cites = cast(dict[str, str], new.source.get("refreshed") or new.source.get("from_facts") or {})

    def place(key: str) -> tuple[bool, bool, str]:
        return key not in fresh, key.startswith(("bear", "bull", "weight")), key

    told: list[str] = []
    for key in sorted(keys, key=place):
        was, now = (figure(new.engine, key, r.inputs.get(key)) for r in (old, new))
        text = f"{words(ticker, new.engine, key, new.inputs)}: {was} to {now}"
        if key in fresh:
            reason = fresh[key].get("reason")
            text += f" (owner: {reason})" if reason else " (owner)"
        elif cite := re.search(r"\[[fs]:\d+\]", str(cites.get(key))):
            text += f" {cite[0]}"
        if told and len("; ".join([*told, text])) > _WHY:
            break
        told.append(textwrap.shorten(text, _WHY, placeholder="…"))
    more = len(keys) - len(told)
    text = "; ".join(told) + (f"; and {more} more" if more else "")
    if abs(effect) < 0.005 and all(k.startswith(("bear", "bull", "weight")) for k in keys):
        text += ". The base value does not move"
    return text
