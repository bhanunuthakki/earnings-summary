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

from kernel import dcf, dcf_drivers, dcf_tabs_driver, dcf_tabs_other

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
        r"open:.*|ytd:.*|seg:.*:base|valuation_date.*|balance_date|fiscal_year_end|"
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
        r"credit_fund\w+|acquired_deferred_revenue_m|cap_ratio|pay_\w+",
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

_PATHS = {key: (label, fmt) for key, label, fmt, _ in dcf_tabs_driver.PATHS}
_NAMED = {
    **{key: label for key, label, _ in dcf_tabs_driver.REPORTED},
    "risk_free_rate": "Treasury yield",
    "total_debt_m": "Funded debt",
    "cash_m": "Cash and investments",
    "fx_to_usd": "US$ per unit of reporting currency",
    "long_run_g": "Long-run growth",
    "ronic": "Return on new capital",
    "overlay": "Overlay product",
}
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
        named = _NAMED | dcf_tabs_driver.opening_names(ticker)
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
    except KeyError:  # an input the group it belongs to has not brought yet
        return None


def _step(groups: Iterable[int], effect: float, why: str, keys: Iterable[str]) -> dict[str, Any]:
    names = [STEPS[n][0] for n in groups] or [ENGINE_STEP]
    label = names[0] if len(names) == 1 else "Several groups of inputs together"
    return {"label": label, "effect": effect, "why": why, "inputs": list(keys)}


TITLES = dcf_tabs_driver.TITLES | dcf_tabs_other.TITLES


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
