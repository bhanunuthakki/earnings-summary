"""``dcf_readiness``: what to know before a DCF run is used, worked out from the run and the store.

Each function answers one question of the workbook, the reader and the ``dcf_check`` gate: how old
the evidence is, which judgment moves the value most, which thesis limits a case crosses, what the
consensus and the peers say. A gap is stated, never filled, and nothing here moves a value.
"""

from __future__ import annotations

import datetime as dt
import itertools
import json
import re
import sqlite3
import statistics
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

from kernel import commitments, dcf, dcf_drivers, market, thesis, valuation
from kernel.dcf_drivers import CASES
from kernel.issuers import currency, kernel_ticker
from kernel.store import KernelStore

# The age in days at which a kind of evidence is stale.
FRESH_DAYS = {
    "price": 5,
    "treasury": 14,
    "near_consensus": 30,
    "peers": 30,
    "reported_quarter": 120,
    "long_consensus": 90,
}
CONSENSUS_GAP = 0.05  # a model further than this from consensus needs a business reason
GUIDANCE_ROOM = 0.01  # beside a guided amount; a guided ratio has the same room in points
MIN_PEERS = valuation.MIN_PEERS
MIN_HISTORY = 8  # dates of a company's own multiple before a median of them is shown
NEAR_YEARS = 2  # forecast years whose consensus is near-term
SAME_END_DAYS = 10  # a 52/53-week year end moves by up to this
OPEX_AND_SBC = "operating_expenses_and_stock_compensation"
GROUPS = {
    "core_growth": "Core growth: customer loss, contraction and expansion",
    "overlay": "Overlay product: penetration, price and use",
    "segment_growth": "Growth of the segments: volume and price",
    "take_rate": "Take rate",
    "sleeve": "Payments and credit: volume, price, book and yield",
    "credit_losses": "Credit losses",
    "inventory": "Inventory days",
    "gross_margin": "Gross margin",
    "deferred_revenue": "Deferred revenue",
    "operating_expenses": "Operating cost leverage",
    "stock_compensation": "Stock compensation leverage",
    OPEX_AND_SBC: "Operating cost and stock compensation leverage together",
    "capital_expenditure": "Capital expenditure",
    "exit_multiple": "Exit multiple",
    "growth": "Revenue growth",
    "margin": "Operating margin",
    "terminal_g": "Long-run growth",
}
_STEPS = {  # the six levers a bear and a bull case move together
    "growth_near": "Growth in the first year",
    "growth_term": "Growth in the last year",
    "margin_near": "Margin in the first year",
    "margin_term": "Margin in the last year",
    "exit_multiple": "Exit multiple",
    "terminal_g": "Long-run growth",
}
_LEVELS = {  # single inputs a bear or a bull case sets
    "holdco_sotp": {
        "carry_accrued_gross": "Carried interest earned, not yet paid",
        "carry_haircut": "Discount on that carried interest",
        "carry_future_net_annual": "Future carried interest",
        "ic_private": "Private and property investments",
        "ic_re_haircut": "Discount on those investments",
    },
    "fintech_sotp": {
        "lending_mult": "Multiple of the lending profit",
        "fs_mult": "Multiple of the financial services profit",
        "tech_mult": "Multiple of the technology profit",
    },
    "onon_economic_fcff": {
        "growth": "Revenue growth",
        "ebitda_margin": "EBITDA margin",
        "sbc": "Stock compensation",
        "rent": "Rent",
        "nonlease_da": "Depreciation without leases",
        "capex": "Capital expenditure",
        "incremental_nwc": "Working capital",
        "tax": "Tax rate",
        "terminal_g": "Long-run growth",
    },
}


# --- the age of the evidence -----------------------------------------------------------------


@dataclass(frozen=True)
class Dated:
    """A kind of evidence and the date of the newest one held; no date is a gap."""

    key: str
    label: str
    day: str | None
    source: str

    @property
    def limit(self) -> int:
        return FRESH_DAYS[self.key]

    def stale(self, on: str) -> bool:
        days = dt.date.fromisoformat(on) - dt.date.fromisoformat(self.day) if self.day else None
        return days is None or days.days > self.limit


def _newest(store: KernelStore, key: str, on: str) -> sqlite3.Row | None:
    found = store.series(key, end=on, latest_only=True)
    return found[0] if found and found[0]["value"] is not None else None


def _day(row: sqlite3.Row | None) -> tuple[str | None, str]:
    if row is None:
        return None, "Nothing is stored"
    return str(row["observed_on"])[:10], f"[s:{row['id']}]"


def _priced(store: KernelStore, row: sqlite3.Row, detail: Mapping[str, Any]) -> Any:
    """The stored price a run used, else the newest one on its date."""
    cite = re.fullmatch(r"\[s:(\d+)\]", str(detail.get("price_cite") or ""))
    if cite and (held := store.series_by_id([int(cite[1])])):
        return held[0]
    name = kernel_ticker(str(row["ticker"]))
    return _newest(store, f"price:{name}", str(row["observed_on"])[:10])


def _yield_day(row: sqlite3.Row) -> str:
    """The day whose Treasury yield a run answers for: the one its assumptions were set on, or
    its own when that yield was stale by then. A later yield never counts against it."""
    made, was_set = str(row["observed_on"])[:10], dcf.inputs_as_of(row)
    age = (dt.date.fromisoformat(made) - dt.date.fromisoformat(was_set)).days
    return was_set if 0 <= age <= FRESH_DAYS["treasury"] else made


def cited(
    store: KernelStore, row: sqlite3.Row, detail: Mapping[str, Any]
) -> dict[str, sqlite3.Row | None]:
    """The stored row the workbook cites for each market input of a run, as of the run."""
    return {
        "price": _priced(store, row, detail),
        "risk_free_rate": _newest(store, dcf.US_10Y, _yield_day(row)),
    }


def freshness(
    store: KernelStore | None, row: sqlite3.Row, consensus: Iterable[Estimate], on: str
) -> list[Dated]:
    """The date behind each kind of evidence, as known on ``on``."""
    detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
    names = {
        "price": "Price in the run",
        "treasury": "Treasury yield",
        "near_consensus": "Consensus, first two years",
        "peers": "Peer multiples",
        "reported_quarter": "Latest reported quarter",
        "long_consensus": "Consensus, later years",
    }
    held: dict[str, tuple[str | None, str]] = {k: (None, "Nothing is stored") for k in names}
    if store is not None:
        ticker = kernel_ticker(str(row["ticker"]))
        market = cited(store, row, detail)
        held["price"] = _day(market["price"])
        held["treasury"] = _day(market["risk_free_rate"])
        held["peers"] = _day(_newest(store, f"valuation:{ticker}:peer_forward_pe_median", on))
        ends = [f.period_end for f in reported(store, ticker, ["fin:revenue"], on)]
        if ends:
            held["reported_quarter"] = max(ends), "Last period end with stored revenue"
    estimates = list(consensus)
    for key, near in (("near_consensus", True), ("long_consensus", False)):
        rows = [e.row for e in estimates if (e.year <= NEAR_YEARS) == near]
        if rows:
            held[key] = _day(min(rows, key=lambda r: str(r["observed_on"])))
    return [Dated(k, label, *held[k]) for k, label in names.items()]


def reported(store: KernelStore, ticker: str, keys: Iterable[str], on: str) -> list[Any]:
    """The issuer's undivided reported figures for ``keys`` on or before ``on``."""
    return dcf._totals(store, ticker, keys, on)  # pyright: ignore[reportPrivateUsage]


# --- what the value rests on -----------------------------------------------------------------


@dataclass(frozen=True)
class Judgment:
    """What a group of levers is worth: the base value per share with the group at its first-year
    level, or for a single setting the wider of its bear and bull moves."""

    key: str
    label: str
    effect: float
    how: str
    one_way: bool = False  # one move only, not the wider of a bear and a bull move


def _base_as(i: Mapping[str, Any], case: str) -> dict[str, Any]:
    """The inputs with ``case`` in the place of the base case."""
    head = f"{case}:"
    rest = {k: v for k, v in i.items() if not (k.startswith("base:") and ":y" in k)}
    return rest | {f"base:{k.removeprefix(head)}": v for k, v in i.items() if k.startswith(head)}


def _driver_judgments(engine: str, i: Mapping[str, Any]) -> list[Judgment]:
    levers = dcf_drivers.levers_in_use(engine, i)
    start = dcf_drivers.value(engine, i)
    groups = {v.group: [w for w in levers if w.group == v.group] for v in levers}
    groups[OPEX_AND_SBC] = groups["operating_expenses"] + groups["stock_compensation"]
    out: list[Judgment] = []
    for name, members in groups.items():
        label = GROUPS.get(name, name.replace("_", " ").capitalize())
        has_paths = any(v.anchors for v in members)
        held = {
            k
            for v in members
            for k in (
                (k for k in i if k.startswith(f"base:{v.key}:y"))
                if v.anchors
                else (f"base:{v.key}",)
            )
        }
        rest = {k: x for k, x in i.items() if k not in held}
        moves: list[float] = []
        for case in ("bear", "bull"):
            swapped = {
                f"base:{k.partition(':')[2]}": i[k]
                for v in members
                for k in (
                    (k for k in i if k.startswith(f"{case}:{v.key}:y"))
                    if v.anchors
                    else (f"{case}:{v.key}",)
                )
                if k in i
            }
            if swapped:
                moves.append(dcf_drivers.value(engine, rest | swapped) - start)
        effect = max(moves, key=abs, default=0.0)
        how = (
            "Base set to its bear or bull path"
            if has_paths
            else "Base set to its bear or bull level"
        )
        out.append(Judgment(name, label, effect, how, False))
    return out


def _level(engine: str, i: Mapping[str, Any], case: str, key: str) -> dict[str, Any]:
    """The base inputs that ``key`` stands for, at their level in ``case``."""
    if engine == "holdco_sotp":
        return {key: dcf.shift(engine, i, case, {})[key]}
    if engine == "fintech_sotp":
        at = [f"{s}_mult" for s in dcf.FINTECH_SEGMENTS].index(key)
        return {key: i.get(f"{case}:{key}", dcf.FINTECH_CASES[case][at])}
    held = {k.removeprefix(f"{case}_"): v for k, v in i.items() if k.startswith(f"{case}_{key}")}
    return {f"base_{k}": v for k, v in held.items()}


def _other_judgments(engine: str, i: Mapping[str, Any]) -> list[Judgment]:
    """The six levers of a model whose cases move them all, one at a time; else each input that
    a case sets. A lever the value does not use is left out."""
    if engine in dcf.SHIFTED:
        own = {"exit_multiple": "Return on new equity"} if engine == "platform_fcfe" else {}
        labels, how = _STEPS | own, "Base moved by the bear or bull step of this lever alone"
    else:
        labels, how = _LEVELS.get(engine, {}), "Base set to its bear or bull level"

    def moved(case: str, key: str) -> dict[str, Any]:
        if engine not in dcf.SHIFTED:
            return {**i, **_level(engine, i, case, key)}
        seed = dcf.BEAR_SEED if case == "bear" else dcf.BULL_SEED
        return dcf.shift(engine, i, case, {key: i.get(f"{case}:{key}", seed[key])})

    start = dcf.value_of(engine, i)
    out: list[Judgment] = []
    for key, label in labels.items() if start is not None else ():
        values = [dcf.value_of(engine, moved(case, key)) for case in ("bear", "bull")]
        effect = max((v - start for v in values if v is not None and start), key=abs, default=0.0)
        if effect:
            out.append(Judgment(key, label, effect, how))
    return out


def judgments(engine: str, i: Mapping[str, Any]) -> list[Judgment]:
    """Each group of levers by what it is worth in dollars per share, largest first."""
    found = (_driver_judgments if engine in dcf_drivers.ENGINES else _other_judgments)(engine, i)
    return sorted(found, key=lambda j: -abs(j.effect))


def do_not_trust(store: KernelStore | None, row: sqlite3.Row, on: str) -> list[tuple[str, str]]:
    """The reasons not to use the run yet: a subject and one plain sentence for each."""
    detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
    source = cast(dict[str, Any], detail.get("source") or {})
    out: list[tuple[str, str]] = []
    if store is not None:
        review = dcf.review_state(store, row, on)
        if review.state in ("unreviewed", "cannot_judge"):
            state = "no usable price" if review.state == "cannot_judge" else "no owner review"
            out.append(("Owner review", f"The value has {state}: {review.why}"))
    checks = cast(dict[str, Any], detail.get("outputs") or {})
    suggested = checks.get("class_suggested")
    if checks.get("class_check") == "UNCLASSIFIED":
        text = "The company class is not set, so the run keeps its own terminal method"
        out.append(("Company class", f"{text}; the growth test suggests {suggested}"))
    elif checks.get("class_check") == "REVIEW":
        text = "The company class differs from the growth test, which suggests"
        out.append(("Company class", f"{text} {suggested}"))
    out += [("Stock compensation", str(v)) for v in cast(list[Any], source.get("sbc_check") or [])]
    out += [(label, str(source[k])) for k, label in _SOURCE_CHECKS.items() if source.get(k)]
    gaps = cast(dict[str, Any], source.get("missing_facts") or {})
    out += [("Missing fact", f"No stored figure for {k}: {why}") for k, why in gaps.items()]
    return [(label, _sentence(v)) for label, v in out]


_SOURCE_CHECKS = {
    "basis_check": "Margin basis",
    "amortization_check": "Amortization",
    "debt_check": "Commercial paper",
    "funding_check": "Credit book funding",
    "lease_check": "Leases",
    "rate_check": "Risk-free rate",
}


def _sentence(text: str) -> str:
    """One line of plain text: commands and key names are for the terminal, not the workbook."""
    text = re.sub(r"; state it with kernel [^;.]*", "", " ".join(text.split()))
    text = re.sub(r"\b(\w+(?:_\w+)+)\b", lambda m: m[1].replace("_", " "), text)
    return text[:1].upper() + text[1:].rstrip(".") + "."


# --- thesis limits ---------------------------------------------------------------------------

_FILLER = frozenset(
    {
        "gaap",
        "usd",
        "total",
        "company",
        "consolidated",
        "reported",
        "of",
        "cc",
        "fxn",
        "fx",
        "neutral",
        "constant",
        "currency",
        "and",
        "the",
    }
)
_EXPAND = {
    "ads": ("advertising",),
    "dap": ("daily", "active", "people"),
    "foa": ("family", "apps"),
    "gcp": ("google", "cloud"),
    "gmv": ("gross", "volume"),
    "tpv": ("payment", "volume"),
    "sub": ("subscription",),
}
_DISQUALIFY_GROWTH = frozenset(
    {
        "margin",
        "loss",
        "npl",
        "roe",
        "nimal",
        "share",
        "intensity",
        "ratio",
        "cost",
        "rate",
        "ebitda",
    }
)
_LINES: dict[frozenset[str], str] = {
    **{
        frozenset(words.split()): line
        for line, forms in {
            "revenue_growth": ("revenue growth", "sales growth", "net sales growth"),
            "subscription_revenue_growth": (
                "subscription revenue growth",
                "subscription revenues growth",
            ),
            "acv_growth": (
                "acv growth",
                "core acv growth",
                "arr growth",
                "subscription arr growth",
            ),
            "gross_volume_growth": (
                "gross bookings growth",
                "gross volume growth",
                "gross value growth",
            ),
            "payment_volume_growth": ("payment volume growth", "payments volume growth"),
            "gross_margin": ("gross margin", "gross profit margin"),
            "operating_margin": ("operating margin", "operating income margin"),
            "non_gaap_operating_margin": ("non operating margin", "adjusted operating margin"),
            "fcf_margin": ("fcf margin", "free cash flow margin"),
            "capex_share": ("capex revenue", "capital expenditure revenue"),
            "sbc_share": ("sbc revenue", "stock based compensation revenue"),
        }.items()
        for words in forms
    }
}
LINE_NAMES = {
    "revenue_growth": "revenue growth",
    "subscription_revenue_growth": "subscription revenue growth",
    "acv_growth": "annual contract value growth",
    "gross_volume_growth": "gross volume growth",
    "payment_volume_growth": "payment volume growth",
    "gross_margin": "gross margin before stock compensation",
    "operating_margin": "GAAP operating margin",
    "non_gaap_operating_margin": "non-GAAP operating margin",
    "fcf_margin": "free cash flow margin before stock compensation",
    "capex_share": "capital expenditure share of revenue",
    "sbc_share": "stock compensation share of revenue",
}


def _norm_words(text: str) -> set[str]:
    raw = re.findall(r"[a-z]+", text.lower().replace("y/y", "yoy"))
    words: set[str] = set()
    for token in raw:
        if token == "yoy":
            words.add("growth")
        elif token in _EXPAND:
            words.update(_EXPAND[token])
        else:
            words.add(token)
    return words - _FILLER


def line_of(kpi: str, spec: dcf_drivers.Spec | None = None) -> tuple[str | None, str | None]:
    """The model line and display label a thesis rule's KPI name means, or ``(None, None)``.

    Checks aggregate model lines first, then matches segment revenue growth and segment volume
    growth generically against the company's declarative spec (when given). Never guesses when
    ambiguous or when a rule asks for a margin/loss/balance-sheet ratio."""
    words = _norm_words(kpi)
    direct = _LINES.get(frozenset(words))
    if direct is not None:
        return direct, LINE_NAMES[direct]
    if spec is not None and spec.overlay:
        ov_tokens = re.findall(r"[a-z]+", spec.overlay.lower())
        overlay_words = _norm_words(spec.overlay) | {
            a + b for a, b in itertools.pairwise(ov_tokens)
        }
        without_overlay = frozenset(words - overlay_words)
        direct_overlay = _LINES.get(without_overlay)
        if direct_overlay is not None:
            return direct_overlay, LINE_NAMES[direct_overlay]
    if spec is None or "growth" not in words or (words & _DISQUALIFY_GROWTH):
        return None, None
    core = words - {"growth", "revenue", "revenues", "sales", "segment", "net"}
    if not core:
        return None, None
    levers = {v.key: v.label for v in spec.levers}
    vol_hits: list[tuple[str, str]] = []
    rev_hits: list[tuple[str, str]] = []
    for seg in spec.segments:
        slot, seg_label = seg.key, seg.label
        seg_words = _norm_words(seg_label)
        if core <= seg_words:
            rev_hits.append((f"seg:{slot}:revenue_growth", f"{seg_label} revenue growth"))
        lev_label = levers.get(f"{slot}_volume", "")
        if lev_label:
            unit_part = lev_label.split(":", 1)[1] if ":" in lev_label else lev_label
            unit_words = _norm_words(unit_part) - {"growth", "revenue", "revenues", "millions"}
            if unit_words and core <= unit_words:
                vol_hits.append((f"seg:{slot}:volume_growth", f"{seg_label} volume growth"))
    if len(vol_hits) == 1 and not (words & {"revenue", "revenues", "sales"}):
        return vol_hits[0]
    if len(rev_hits) == 1:
        return rev_hits[0]
    return None, None


def forecast(engine: str, i: Mapping[str, Any], case: str) -> list[dict[str, float]]:
    """The forecast ratios of one case a thesis limit can be read against, first year first. No
    input states last year's subscription revenue, so its growth starts in the second year."""
    if engine == "fcff":
        return _fcff_forecast(i, case)
    if engine not in dcf_drivers.ENGINES:
        return []
    before, subscribed = float(i["open:revenue_m"]), None
    prev_acv = (
        float(i["open:core_acv_m"]) + float(i.get("open:overlay_acv_m", 0.0))
        if "open:core_acv_m" in i
        else None
    )
    prev_vol = sum(
        float(i[f"open:{slot}_volume_m"])
        for slot in dcf_drivers.SLOTS
        if f"open:{slot}_volume_m" in i
    )
    prev_seg: dict[str, float | None] = {
        slot: (float(i[f"open:{slot}_revenue_m"]) if f"open:{slot}_revenue_m" in i else None)
        for slot in dcf_drivers.SLOTS
    }
    out: list[dict[str, float]] = []
    for r in dcf_drivers.ENGINES[engine](_base_as(i, case))["rows"]:
        revenue = float(r["revenue"])
        item: dict[str, float] = {
            "revenue_growth": revenue / before - 1,
            "gross_margin": r["gross_profit"] / revenue,
            "operating_margin": r["ebit"] / revenue,
            "non_gaap_operating_margin": r["non_gaap_operating_income"] / revenue,
            "fcf_margin": (r["owner_fcf"] + r["sbc"]) / revenue,
            "capex_share": r["capex"] / revenue,
            "sbc_share": r["sbc"] / revenue,
        }
        now = r.get("subscription_revenue")
        if now is not None and subscribed:
            item["subscription_revenue_growth"] = float(now) / subscribed - 1
        acv_now = r.get("acv")
        if acv_now is not None and prev_acv:
            item["acv_growth"] = float(acv_now) / prev_acv - 1
        vol_now = r.get("volume")
        if vol_now is not None and prev_vol:
            item["gross_volume_growth"] = float(vol_now) / prev_vol - 1
        if "payment_volume_growth" in r:
            item["payment_volume_growth"] = float(r["payment_volume_growth"])
        for slot in dcf_drivers.SLOTS:
            if f"{slot}_volume_growth" in r:
                item[f"seg:{slot}:volume_growth"] = float(r[f"{slot}_volume_growth"])
            seg_now = r.get(slot)
            if seg_now is not None:
                prev_val = prev_seg[slot]
                if prev_val:
                    item[f"seg:{slot}:revenue_growth"] = float(seg_now) / prev_val - 1
                prev_seg[slot] = float(seg_now)
        out.append(item)
        before, subscribed = revenue, float(now) if now is not None else None
        if acv_now is not None:
            prev_acv = float(acv_now)
        if vol_now is not None:
            prev_vol = float(vol_now)
    return out


def _fcff_forecast(i: Mapping[str, Any], case: str) -> list[dict[str, float]]:
    """The model holds no gross profit. Its margin is GAAP, or gives it less the stated rate."""
    if case != "base":
        seed = dcf.BEAR_SEED if case == "bear" else dcf.BULL_SEED
        deltas = {k: i.get(f"{case}:{k}", v) for k, v in seed.items()}
        i = dcf.shift("fcff", i, case, deltas)
    first, last = (float(i.get(k) or 0.0) for k in ("near_sbc_pct", "terminal_sbc_pct"))
    before = sum(float(i[f"seg:{s}:base"]) for s in dcf.segments(i))
    out: list[dict[str, float]] = []
    for n, r in enumerate(dcf.fcff(i)["rows"]):
        revenue, margin = float(r["revenue"]), r["ebit"] / r["revenue"]
        rate = first + (last - first) * n / (dcf.YEARS - 1)
        held = {"revenue_growth": revenue / before - 1, "capex_share": r["capex"] / revenue}
        if i.get("margin_basis") == "gaap":
            held["operating_margin"] = margin
        else:
            held |= {"non_gaap_operating_margin": margin, "operating_margin": margin - rate}
        out.append(held)
        before = revenue
    return out


@dataclass(frozen=True)
class Limit:
    """A thesis rule against the bear and base forecasts: the first year past it, if any."""

    rule_id: str
    name: str
    text: str
    crossed: dict[str, tuple[int, float]]  # case: forecast year, value there
    tested: bool
    since: int = 1  # the first forecast year the model has the measure for


def thesis_limits(ticker: str, engine: str, i: Mapping[str, Any]) -> list[Limit]:
    """Each thesis rule with the first forecast year the bear and the base case cross it. A rule
    is quarterly and the model is annual, so a crossing is a question, not a broken thesis."""
    found = thesis.get(ticker)
    if found is None:
        return []
    spec = dcf_drivers.load_spec(ticker) if engine in dcf_drivers.ENGINES else None
    paths = {case: forecast(engine, i, case) for case in ("bear", "base")}
    out: list[Limit] = []
    for rule in found.rules.values():
        line, label = line_of(rule.kpi_name, spec)
        past = _past(rule.comparator)
        text = _limit_text(rule)
        crossed: dict[str, tuple[int, float]] = {}
        held = {
            case: {year: r[line] for year, r in enumerate(years, 1) if line in r}
            for case, years in paths.items()
        }
        if past is None or line is None or not all(held.values()):
            if rule.kpi_name:
                out.append(Limit(rule.rule_id, rule.kpi_name, text, crossed, tested=False))
            continue
        for case, years in held.items():
            for year, value in years.items():
                shown = thesis.convert(value, "ratio", rule.unit)
                if shown is not None and past(shown, rule.threshold):
                    crossed[case] = year, value
                    break
        since = min(held["base"])
        out.append(Limit(rule.rule_id, label or LINE_NAMES[str(line)], text, crossed, True, since))
    return out


@dataclass(frozen=True)
class Broken:
    """A break rule that the reported quarters crossed."""

    rule_id: str
    words: str  # the measure and its limit
    quarters: tuple[tuple[str, str, str], ...]  # each quarter, newest first: name, figure, cite


def broken_rules(store: KernelStore | None, ticker: str, on: str) -> list[Broken]:
    """The thesis rules the last judged quarter broke. ``thesis_limits`` tests the forecast; this
    is what the company reported. A watch signal and the rollup line are not rules."""
    issuer = store.issuer_id(ticker) if store is not None else None
    found = thesis.get(ticker)
    if store is None or issuer is None or found is None:
        return []
    period = next((p for p in store.thesis_periods(issuer) if p <= on), None)
    out: list[Broken] = []
    for row in store.thesis_checks(issuer, period) if period else ():
        rule = found.rules.get(str(row["line_key"]))
        if row["status"] != "broken" or row["soft"] or rule is None:
            continue
        held = cast(dict[str, Any], json.loads(row["citations_json"] or "{}"))
        quarters = tuple(
            (f"{kind} to {end}", _in_unit(float(value), rule.unit), f"[f:{fact}]")
            for end, kind, value, fact in cast(list[list[Any]], held.get("quarters") or [])
            if value is not None and fact is not None
        )
        out.append(Broken(rule.rule_id, _limit_text(rule), quarters))
    return out


def _limit_text(rule: thesis.Rule) -> str:
    name = rule.kpi_name or rule.rule_id.replace("_", " ")
    sign = SIGNS.get(rule.comparator, rule.comparator)
    return f"{name} {sign} {_in_unit(rule.threshold, rule.unit)}"


def _in_unit(value: float, unit: str) -> str:
    return f"{value:.4g}%" if unit == "percent" else f"{value:.6g} {unit}"


SIGNS = {"lt": "below", "gt": "above", "le": "at or below", "ge": "at or above"}
SIGNS |= {"lte": SIGNS["le"], "gte": SIGNS["ge"]}


def _past(comparator: str) -> Callable[[float, float], bool] | None:
    return thesis._COMPARE.get(comparator)  # pyright: ignore[reportPrivateUsage]


# --- consensus, guidance and peers -----------------------------------------------------------


@dataclass(frozen=True)
class Estimate:
    """The consensus for one forecast year, in the model's units."""

    measure: str  # revenue or eps
    year: int
    value: float
    ago: float | None  # the same estimate 90 days earlier
    row: sqlite3.Row


def year_ends(first: dt.date) -> list[dt.date]:
    """The end of each forecast year; a February 29 year end falls on the 28th."""
    day = 28 if (first.month, first.day) == (2, 29) else first.day
    return [first, *(dt.date(first.year + n, first.month, day) for n in range(1, 10))]


def estimates(store: KernelStore | None, ticker: str, first: dt.date, on: str) -> list[Estimate]:
    """The stored consensus revenue (millions) and EPS that fall on the model's fiscal years."""
    if store is None:
        return []
    out: list[Estimate] = []
    ends = year_ends(first)
    for measure, scale in (("revenue", 1e6), ("eps", 1.0)):
        for end, row in market.current_consensus(store, ticker, measure, on).items():
            day = dt.date.fromisoformat(end)
            year = next((n for n, e in enumerate(ends, 1) if abs((day - e).days) <= 10), None)
            if year is None:
                continue
            held = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
            ago = cast(dict[str, Any], held.get("trend") or {}).get("90")
            old = float(ago) / scale if isinstance(ago, (int, float)) else None
            out.append(Estimate(measure, year, float(row["value"]) / scale, old, row))
    return out


_GUIDED = {
    "revenue": ("revenue",),
    "subscription_revenue": ("subscription_revenue", "subscription_revenues"),
    "gaap_operating_margin": ("operating_margin", "gaap_operating_margin"),
    "non_gaap_operating_margin": ("non_gaap_operating_margin", "adjusted_operating_margin"),
    "adjusted_ebitda_margin": ("adjusted_ebitda_margin",),
    "capital_expenditure": ("capital_expenditure", "capital_expenditures", "capex"),
    "free_cash_flow_margin": ("free_cash_flow_margin", "fcf_margin"),
    "non_gaap_eps": ("non_gaap_eps", "eps_non_gaap", "adjusted_eps"),
}


_SUBSCRIPTION = re.compile(r"\bsubscriptions? revenues?\b")
_SALES = re.compile(r"\b(?:subscriptions? )?(?:revenues?|sales)\b")
_SEGMENT = re.compile(r"seg(?:ment)?:revenues?\[[^=\]]+=subscriptions?(?: and circulation)?\]")
_PART = re.compile(r"seg(?:ment)?:")
_NON_GAAP = re.compile(r"\bnon-?\s?gaap\b|\badjusted\b")
_MEASURE = re.compile(r"\b(?:margin|eps|earnings|income|profit)\b")
_FIGURE = re.compile(r"\d[\d,]*(?:\.\d+)?")
_YEAR = re.compile(r"20\d\d")


def _figures(quote: str) -> list[tuple[re.Match[str], float]]:
    """The figures of a quote; a bare year is not one."""
    found = [m for m in _FIGURE.finditer(quote) if not _YEAR.fullmatch(m[0])]
    return [(m, float(m[0].replace(",", ""))) for m in found]


def _is_figure(shown: float, value: float) -> bool:
    room = 5e-4 * abs(value)
    return any(abs(shown * scale - abs(value)) <= room for scale in (1, 1e3, 1e6, 1e9))


def _basis(quote: str, value: float) -> str | None:
    """Whether a quote states ``value`` as a GAAP figure or an adjusted one; None when it says
    neither or both. Only the words about that figure count, from the last measure named before
    it: "operating margin of 30%, and GAAP shares of 1.04 billion" names no basis for the 30%."""
    figures = _figures(quote)
    at = next((m.start() for m, shown in figures if _is_figure(shown, value)), None)
    if at is not None:
        named = max((m.start() for m in _MEASURE.finditer(quote, 0, at)), default=0)
        start = max((m.end() for m, _ in figures if m.end() <= named), default=0)
        quote = quote[start:at]
    adjusted = bool(_NON_GAAP.search(quote))
    gaap = "gaap" in _NON_GAAP.sub(" ", quote)
    return None if adjusted == gaap else "gaap" if gaap else "non_gaap"


def _claimed_basis(claim: commitments.Claim) -> str | None:
    return _basis(" ".join(claim.quote.lower().split()), claim.low)


def _guided_line(claim: commitments.Claim) -> tuple[str, bool] | None:
    """The model line a guidance claim is about, and whether its key alone says so. A key can be
    wider than the words: a figure for subscription revenue is stored under revenue, and an
    adjusted one under the GAAP measure, so the quote decides between two lines of one family.
    The revenue of a segment is never total revenue, and most models have no line for it."""
    key, quote = claim.metric_key.lower(), " ".join(claim.quote.lower().split())
    if _SEGMENT.fullmatch(key):
        return "subscription_revenue", True
    name = key.rpartition(":")[2]
    if name in ("eps", "eps_diluted"):
        return ("non_gaap_eps", False) if _claimed_basis(claim) == "non_gaap" else None
    line = next((k for k, names in _GUIDED.items() if name in names), None)
    if line == "gaap_operating_margin" and _claimed_basis(claim) == "non_gaap":
        return "non_gaap_operating_margin", False
    if line == "revenue" and _is_subscription(quote, claim.low):
        return "subscription_revenue", False
    return None if line is None or _PART.match(key) else (line, True)


def _is_subscription(quote: str, value: float) -> bool:
    """Whether the figure in a revenue quote is subscription revenue: the only revenue it names,
    or the one named last before the figure."""
    named = [(m.start(), bool(_SUBSCRIPTION.fullmatch(m[0]))) for m in _SALES.finditer(quote)]
    if len({kind for _, kind in named}) < 2:
        return bool(named) and named[0][1]
    for m, shown in _figures(quote):
        if _is_figure(shown, value):
            before = [kind for at, kind in named if at < m.start()]
            return before[-1] if before else named[0][1]
    return False


@dataclass(frozen=True)
class Guided:
    """A year's company guidance for one model line, in the model's units."""

    line: str
    low: float
    high: float
    cite: str

    def met(self, value: float) -> bool:
        room = GUIDANCE_ROOM if self.line.endswith("_margin") else GUIDANCE_ROOM * abs(self.low)
        return self.low - room <= value <= self.high + room


_MARGINS = ("gaap_operating_margin", "non_gaap_operating_margin")
WIDE_ADD_BACK = 0.05  # stock compensation over this part of revenue sets the two margins apart


def _adjusted(
    claim: commitments.Claim, said: Sequence[tuple[commitments.Claim, str]], middle: float | None
) -> bool:
    """Whether an operating margin that names no basis is the adjusted one. The company's other
    statements for the year decide first: a lower GAAP margin in the same quarter, or only
    adjusted margins. With neither, it is adjusted when it is nearer to last year's margin before
    stock compensation than to the GAAP one (``middle`` is halfway between them)."""
    if _claimed_basis(claim) is not None:
        return False
    gaap = [c for c, _ in said if _claimed_basis(c) == "gaap"]
    if gaap:
        return any(c.made == claim.made and c.low < claim.low for c in gaap)
    if any(line == "non_gaap_operating_margin" for _, line in said):
        return True
    low = thesis.convert(claim.low, claim.unit, "ratio")
    return middle is not None and low is not None and low > middle


def _middle_margin(store: KernelStore, ticker: str, end: dt.date) -> float | None:
    """Halfway between the last full year's GAAP operating margin and the one before stock
    compensation; None when a figure is not stored or the two are too close to tell apart."""
    keys = [f"fin:{k}" for k in ("revenue", "operating_income", "stock_based_compensation")]
    years: dict[str, dict[str, float]] = {}
    for f in reported(store, ticker, keys, end.isoformat()):
        if f.period_type == "FY" and dt.date.fromisoformat(f.period_end) < end - dt.timedelta(
            days=SAME_END_DAYS
        ):
            years.setdefault(f.period_end, {})[f.metric_key] = float(f.value)
    if not years:
        return None
    last = years[max(years)]
    sale, income, paid = (last.get(k) for k in keys)
    if not sale or income is None or paid is None or paid < WIDE_ADD_BACK * sale:
        return None
    return (income + paid / 2) / sale


def guidance(store: KernelStore | None, ticker: str, end: dt.date) -> dict[str, Guided]:
    """The newest full-year guidance stored for the fiscal year that ends on ``end``. Several
    lines can share one stored metric, so every statement is read, not the last one of each.
    ``_adjusted`` decides which operating margin a statement means when it names no basis."""
    if store is None or store.issuer_id(ticker) is None:
        return {}
    out: dict[str, tuple[tuple[Any, ...], Guided]] = {}
    found = [
        (claim, *line)
        for claim in commitments.claims(store, ticker, every=True)
        if claim.span == "year"
        and abs((dt.date.fromisoformat(claim.target[:10]) - end).days) <= SAME_END_DAYS
        and (line := _guided_line(claim)) is not None
    ]
    margins = [(c, line) for c, line, _ in found if line in _MARGINS]
    middle = _middle_margin(store, ticker, end)
    for claim, line, exact in found:
        if line == "gaap_operating_margin" and _adjusted(claim, margins, middle):
            line, exact = "non_gaap_operating_margin", False
        if line.endswith("_margin"):
            scale = thesis.convert(1.0, claim.unit, "ratio")
        elif re.fullmatch(r"[A-Z]{3}", claim.unit or "") and claim.unit != currency(ticker):
            continue  # a figure in another currency is not the model's line
        else:
            scale = 1.0 if line.endswith("eps") else 1e-6
        if scale is None:
            continue
        low = claim.low * scale
        high = low if claim.high is None else claim.high * scale
        rank = (claim.legacy is None, claim.made, exact, claim.fact_id)
        if line not in out or out[line][0] < rank:
            out[line] = rank, Guided(line, low, high, f"[f:{claim.fact_id}]")
    return {k: v for k, (_, v) in out.items()}


@dataclass(frozen=True)
class Peer:
    ticker: str
    multiple: float | None
    cite: str
    reason: str | None = None  # why it is beside the median, not in it


_MEMBERS = "Members: {}. It tests the multiple and never sets a value"


def members_note(names: Iterable[str]) -> str:
    """The note on the peer median. ``members_of`` reads the names back."""
    return _MEMBERS.format(", ".join(names))


def members_of(note: str) -> set[str]:
    """The tickers a note on the peer median names. A foreign one can hold a full stop, a hyphen
    or only digits (``EDR.MC``, ``BRK-B``, ``1548.HK``), so the text after the list ends it."""
    start, end = _MEMBERS.split("{}")
    found = note.removeprefix(start).removesuffix(end)
    return set(found.split(", ")) if note == start + found + end and found else set()


def peers(store: KernelStore | None, ticker: str, on: str) -> tuple[list[Peer], list[Peer]]:
    """The curated names in the forward P/E median and those shown beside it with the reason."""
    group = valuation.peer_set(ticker)

    def peer(name: str, reason: str | None = None) -> Peer:
        row = _newest(store, f"valuation:{name}:forward_pe", on) if store is not None else None
        if row is None:
            return Peer(name, None, "No multiple is stored", reason)
        return Peer(name, float(row["value"]), f"[s:{row['id']}]", reason)

    return [peer(p) for p in group["median"]], [
        peer(p["ticker"], p["reason"]) for p in group["shown"]
    ]


def stored_median(
    store: KernelStore | None, ticker: str, on: str, members: Sequence[Peer]
) -> tuple[float | None, str]:
    """The peer median of the last market update and what it holds. It stands beside the median of
    the workbook only when both have the same names; the set can change between two updates."""
    key = f"valuation:{ticker}:peer_forward_pe_median"
    row = _newest(store, key, on) if store is not None else None
    if row is None:
        return None, "No median is stored"
    held = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
    day, cite = str(row["observed_on"])[:10], f"[s:{row['id']}]"
    used = held.get("used")
    if not isinstance(used, list) or set(cast(list[str], used)) != {p.ticker for p in members}:
        names = ", ".join(cast(list[str], used or ["it names none"]))
        return None, f"Not compared: that of {day} holds another set of names ({names}). {cite}"
    same = set(held.get("inputs") or ()) == {p.cite for p in members}
    what = "The same names and multiples" if same else f"The same names, at their prices of {day}"
    return float(row["value"]), f"{what}. {cite}"


@dataclass(frozen=True)
class Own:
    """The company's forward P/E now and the median of its stored history."""

    now: float | None
    usual: float | None
    cite: str
    span: str


def own_multiple(store: KernelStore | None, ticker: str, on: str) -> Own:
    held = store.series(f"valuation:{ticker}:forward_pe", end=on) if store is not None else []
    days = {str(r["observed_on"])[:10]: r for r in held if r["value"] is not None}
    if not days:
        return Own(None, None, "No multiple is stored", "No history is stored")
    newest = days[max(days)]
    now, cite = float(newest["value"]), f"[s:{newest['id']}]"
    if len(days) < MIN_HISTORY:
        return Own(now, None, cite, f"Only {len(days)} dates are stored; {MIN_HISTORY} are needed")
    usual = statistics.median(float(r["value"]) for r in days.values())
    return Own(now, usual, cite, f"{len(days)} dates from {min(days)} to {max(days)}")


@dataclass(frozen=True)
class Trailing:
    """The company's trailing GAAP P/E now and among its month-ends of the last years. It has a
    longer history than the forward multiple and another basis, so the two are never mixed."""

    now: float
    cite: str
    span: str
    usual: float | None = None
    low: float | None = None
    high: float | None = None
    share: float | None = None  # of the month-ends at or below today's
    history: str = ""  # the cite of the history
    low_on: str = ""  # the month-end of the lowest and of the highest; an old row names neither
    high_on: str = ""


def own_trailing(store: KernelStore | None, ticker: str, on: str) -> Trailing | None:
    """None where no trailing multiple is stored; the history of another day is not used."""
    row = _newest(store, f"valuation:{ticker}:trailing_pe", on) if store is not None else None
    if store is None or row is None:
        return None
    now, cite = float(row["value"]), f"[s:{row['id']}]"
    past = _newest(store, f"valuation:{ticker}:trailing_pe_percentile", on)
    if past is None or past["observed_on"] != row["observed_on"]:
        return Trailing(now, cite, "No history is stored with this multiple")
    held = cast(dict[str, Any], json.loads(past["detail_json"] or "{}"))
    usual, low, high = (_figure(held.get(k)) for k in ("median", "low", "high"))
    months = held.get("months")
    span = f"{months} month-ends" if isinstance(months, int) else "Month-ends"
    span += f" of the last {valuation.PERCENTILE_YEARS} years"
    if held.get("first_month") and held.get("last_month"):
        span += f", {held['first_month']} to {held['last_month']}"
    days = (str(held.get(k) or "") for k in ("low_on", "high_on"))
    share, history = float(past["value"]), f"[s:{past['id']}]"
    return Trailing(now, cite, span, usual, low, high, share, history, *days)


def _figure(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None


def cases(row: sqlite3.Row) -> dict[str, float | None]:
    """The run's stored bear, base and bull value per share."""
    held = cast(dict[str, Any], json.loads(row["detail_json"] or "{}").get("scenarios") or {})
    return {c: cast(dict[str, Any], held.get(c) or {}).get("value_per_share") for c in CASES}
