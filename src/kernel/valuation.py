"""``calc.valuation``: dated multiples, then the latest DCF, as cited ``series`` rows.

Owner order (2026-11-05): forward P/E on aligned fiscal years, the 90-day EPS revision and
multiple change, FCF yield, peer forward multiples and the name's own trailing-multiple
percentile lead; a DCF follows with its date and whether it predates the latest print.

Each figure is a ``valuation`` row whose ``detail_json`` names its inputs (series rows and
facts), so ``[s:<id>]`` cites trace to a price, a consensus estimate or a reported fact. A
consensus estimate is converted to the quote currency before any multiple; a trailing GAAP
multiple converts foreign-currency earnings to a USD quote only when ``issuers.json`` records
the depositary share ratio or ordinary USD listing (otherwise stated, not guessed). ``line``
writes the gated valuation paragraph every readout and pre-earnings brief carries.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import functools
import json
import math
import re
import sqlite3
import statistics
from collections.abc import Sequence
from dataclasses import dataclass, field
from importlib import resources
from statistics import median
from typing import Any, TypedDict, cast

from kernel import artifacts, calc, dcf, issuers, market, thesis
from kernel.facts import ResolvedFact
from kernel.store import KernelStore

PUBLISHER = "kernel.valuation"
HEADING = "## Valuation"
# The whole line: "## Valuation drivers" is the writer's own section.
HEADING_RE = re.compile(rf"^{re.escape(HEADING)}[ \t]*$", re.MULTILINE)
PUBLISHERS = {"yahoo_finance": "Yahoo Finance", "kernel.dcf": "kernel DCF"}
LAG_DAYS = 45  # a quarter's figures count from 45 days after it ends
PERCENTILE_YEARS = 5
PERCENTILE_METHOD = "month_end_split_adjusted@2"  # the share counts on the closes' split basis
MIN_PEERS = 3  # a median of one or two names says more about them than about the group
# DCF engines with a loan book. Loans made and deposits taken run through a lender's operating
# cash flow, so its "free cash flow" is balance-sheet growth, not cash the owner could take.
CREDIT_ENGINES = frozenset({"meli_sotp", "platform_fcfe", "bank_excess_return", "fintech_sotp"})
ENGINE_NAMES = {
    "fcff": "FCFF",
    "platform_fcfe": "platform FCFE",
    "onon_economic_fcff": "economic FCFF",
    "excess_return": "excess-return",
    "bank_excess_return": "excess-return",
    "reit_affo": "AFFO",
    "driver:acv": "ACV driver",
    "driver:capacity_capex": "capacity driver",
    "driver:wafer": "wafer driver",
    "driver:take_rate": "take-rate driver",
    "driver:modular": "modular driver",
}


@dataclass
class Valuation:
    ticker: str
    as_of: str
    rows: dict[str, sqlite3.Row] = field(default_factory=dict[str, sqlite3.Row])
    peers: list[sqlite3.Row] = field(default_factory=list[sqlite3.Row])
    shown: list[sqlite3.Row] = field(default_factory=list[sqlite3.Row])  # outside the median
    gaps: list[str] = field(default_factory=list[str])
    review: str | None = None  # what must be said beside the DCF (``dcf.Review.note``)

    def cite(self, name: str) -> str:
        return f"[s:{self.rows[name]['id']}]"

    def evidence(self) -> dict[str, dict[str, Any]]:
        """Every row as writer evidence, the DCF's with its ``review`` note when it has one and
        the peer median with each peer named."""
        noted = {"review": self.review} if self.review else {}
        out = {
            name: cited(row) | (noted if name.startswith("dcf") else {})
            for name, row in self.rows.items()
        }
        if "peer_median" in out:
            for key, rows in (("peers", self.peers), ("beside_the_median", self.shown)):
                if rows:
                    out["peer_median"][key] = [
                        {"ticker": row["ticker"], "forward_pe": row["value"], "cite": _cite(row)}
                        for row in rows
                    ]
        return out


def cited(row: Any) -> dict[str, Any]:
    """One series row as writer evidence: its cite, value and publisher (reasons when null)."""
    detail = json.loads(row["detail_json"] or "{}")
    extra = (
        {"unavailable": detail}
        if row["value"] is None
        else {k: detail[k] for k in ("label", "formula") if detail.get(k)}
    )
    return (
        {
            "cite": f"[s:{row['id']}]",
            "value": row["value"],
            "unit": row["unit"],
            "observed_on": row["observed_on"],
            "publisher": row["publisher"],
        }
        | {k: row[k] for k in ("period_end", "currency") if row[k]}
        | extra
    )


def sync_market(
    store: KernelStore, names: Sequence[str], today: dt.date, *, with_peers: bool = True
) -> list[market.Synced]:
    """Quotes, consensus and closes for ``names`` and (once a day, recent closes only) their peers."""
    names = list(dict.fromkeys(issuers.kernel_ticker(t) for t in names))
    source = market.Yahoo()
    done = [market.sync(store, t, source, today=today) for t in names]
    if not with_peers:
        return done
    day = today.isoformat()
    sets = [peer_set(t) for t in names]
    # Check market_cap (written only by market.sync), not price (which risk.sync also writes).
    others = sorted(
        p
        for p in (
            {p for s in sets for p in (*s["median"], *(x["ticker"] for x in s["shown"]))}
            - set(names)
        )
        if not store.series(f"market_cap:{p}", start=day, end=day, latest_only=True)
    )
    return done + [market.sync(store, t, source, today=today, peer=True) for t in others]


@functools.cache  # a packaged file: read once per process
def _peer_file() -> dict[str, object]:
    return cast(
        dict[str, object],
        json.loads(resources.files("kernel").joinpath("peers.json").read_text("utf-8")),
    )


class ShownPeer(TypedDict):
    ticker: str
    reason: str


class PeerSet(TypedDict):
    basis: str | None  # why these names compare; None for a list nobody has reviewed
    median: list[str]
    shown: list[ShownPeer]  # printed beside the median, never in it
    excluded_sectors: list[str]


def sector_names(sector: str) -> frozenset[str]:
    """The names of a sector whose economics differ from the companies a set excludes it for."""
    held = cast(dict[str, list[str]], _peer_file().get("_sectors") or {})
    return frozenset(held.get(sector, ()))


def peer_name(ticker: str) -> str | None:
    """What prose calls a peer of a curated set ("Salesforce"), where that is not its ticker."""
    return cast(dict[str, str], _peer_file().get("_names") or {}).get(ticker)


def peer_set(ticker: str) -> PeerSet:
    """The curated comparison set of ``ticker``. An entry is a plain list (the median names) or
    an object with a basis, the names left beside the median and the reason for each."""
    found = _peer_file().get(issuers.kernel_ticker(ticker))
    entry = cast(
        dict[str, Any], found if isinstance(found, dict) else {"median": found if found else []}
    )
    names = dict.fromkeys(issuers.kernel_ticker(str(p)) for p in entry["median"])
    return {
        "basis": entry.get("basis"),
        "median": list(names),
        "shown": [
            {"ticker": issuers.kernel_ticker(str(p["ticker"])), "reason": str(p["reason"])}
            for p in entry.get("shown", ())
        ],
        "excluded_sectors": [str(x) for x in entry.get("excluded_sectors", ())],
    }


def peers(ticker: str) -> list[str]:
    """The names in the peer median."""
    return peer_set(ticker)["median"]


def _latest(store: KernelStore, key: str, day: str) -> sqlite3.Row | None:
    found = store.series(key, end=day, latest_only=True)
    return found[0] if found and found[0]["value"] is not None else None


def _save(
    store: KernelStore,
    ticker: str,
    name: str,
    day: str,
    value: float | None,
    unit: str,
    inputs: Sequence[str],
    formula: str,
    period_end: str | None = None,
    **detail: Any,
) -> sqlite3.Row:
    """Store one valuation figure; an identical figure for the same day is reused, and a changed
    one supersedes it, so one figure is current for a day."""
    key = f"valuation:{ticker}:{name}"
    body = json.dumps({"formula": formula, "inputs": list(inputs), **detail}, sort_keys=True)
    held = store.series(key, start=day, end=day)
    if held and held[-1]["value"] == value and held[-1]["detail_json"] == body:
        return held[-1]
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="microseconds")
    row_id = store.add_series(
        [
            {
                "series_key": key,
                "ticker": ticker,
                "kind": "valuation",
                "observed_on": day,
                "period_end": period_end,
                "value": value,
                "unit": unit,
                "currency": None,
                "publisher": PUBLISHER,
                "detail_json": body,
                "captured_at": stamp,
                "supersedes_id": int(held[-1]["id"]) if held else None,
            }
        ]
    )[0]
    return store.series_by_id([row_id])[0]


def _cite(row: sqlite3.Row) -> str:
    return f"[s:{row['id']}]"


def aligned_end(ends: Sequence[str], as_of: dt.date) -> str | None:
    """The fiscal year ending nearest 365 days after ``as_of``, within 198 days: half the
    longest gap ``market.fiscal_year_ends`` leaves between two years, so one always fits."""
    target = as_of + dt.timedelta(days=365)
    scored = sorted(ends, key=lambda end: abs((dt.date.fromisoformat(end) - target).days))
    return (
        scored[0]
        if scored and abs((dt.date.fromisoformat(scored[0]) - target).days) <= 198
        else None
    )


def forward(
    store: KernelStore, ticker: str, as_of: dt.date
) -> tuple[dict[str, sqlite3.Row], str | None]:
    """Forward P/E on the aligned year, its 90-day change and the EPS revision."""
    day = as_of.isoformat()
    price = _latest(store, f"price:{ticker}", day)
    if price is None:
        return {}, "no_price"
    estimates = market.current_consensus(store, ticker, "eps", day)
    end = aligned_end(list(estimates), as_of)
    if end is None:
        return {"price": price}, "no_aligned_consensus"
    eps = estimates[end]
    quote_ccy = str(price["currency"] or "USD")
    converted = market.to_currency(
        store, float(eps["value"]), str(eps["currency"] or quote_ccy), quote_ccy, day
    )
    if converted is None:
        return {"price": price, "eps": eps}, "no_fx_for_consensus"
    eps_value, fx_id = converted
    if eps_value <= 0:
        return {"price": price, "eps": eps}, "nonpositive_consensus_eps"
    inputs = [_cite(price), _cite(eps)] + ([f"[s:{fx_id}]"] if fx_id else [])
    out = {"price": price, "eps": eps}
    out["forward_pe"] = _save(
        store,
        ticker,
        "forward_pe",
        day,
        float(price["value"]) / eps_value,
        "x",
        inputs,
        "price / consensus EPS for the aligned fiscal year, in the quote currency",
        end,
        fiscal_year_end=end,
        consensus_currency=eps["currency"],
    )
    trend = cast(dict[str, object], json.loads(eps["detail_json"] or "{}").get("trend") or {})
    then = trend.get("90")
    old_price = _latest(store, f"price:{ticker}", (as_of - dt.timedelta(days=90)).isoformat())
    if isinstance(then, (int, float)) and then > 0:
        out["eps_revision_90d"] = _save(
            store,
            ticker,
            "eps_revision_90d",
            day,
            float(eps["value"]) / float(then) - 1,
            "ratio",
            [_cite(eps)],
            "consensus EPS now / 90 days ago - 1 (publisher's trend)",
            end,
        )
        if old_price is not None:
            old_pe = float(old_price["value"]) / (eps_value * float(then) / float(eps["value"]))
            out["forward_pe_90d_change"] = _save(
                store,
                ticker,
                "forward_pe_90d_change",
                day,
                float(out["forward_pe"]["value"]) - old_pe,
                "x",
                [_cite(price), _cite(old_price), _cite(eps)],
                "forward P/E now - (price 90 days ago / consensus EPS 90 days ago)",
                end,
            )
    return out, None


def _ttm_vs_cap(
    store: KernelStore,
    ticker: str,
    as_of: dt.date,
    seed_metric: str,
    formula_id: str,
    fx_gap: str,
    missing_gap: str,
    *,
    positive: bool = False,
) -> tuple[tuple[sqlite3.Row, int, str, float, list[str]] | None, int | None, str | None]:
    day = as_of.isoformat()
    cap = _latest(store, f"market_cap:{ticker}", day)
    if cap is None:
        return None, None, "no_market_cap"
    quarters = sorted(
        {
            f.period_end
            for f in calc.series(store, ticker, seed_metric).values()
            if (f.period_type or "").startswith("Q") and f.period_end <= day
        },
        reverse=True,
    )
    for period in quarters[:2]:
        derived = calc.derive(store, ticker, formula_id, period, None)
        if isinstance(derived, calc.Failure) or (positive and derived[1].value <= 0):
            continue
        fact_id, outcome = derived
        converted = market.to_currency(
            store, outcome.value, outcome.unit, str(cap["currency"] or "USD"), day
        )
        if converted is None:
            return None, fact_id, fx_gap
        fx = [f"[s:{converted[1]}]"] if converted[1] else []
        return (cap, fact_id, period, converted[0], fx), fact_id, None
    return None, None, missing_gap


def is_lender(store: KernelStore, ticker: str) -> bool:
    """True when a stored DCF run values the issuer with a loan book (``CREDIT_ENGINES``). It
    says what the business is, so a run dated after the question still answers it. The limit: a
    lender with no such run is not recognised, and one run on the wrong engine marks an issuer."""
    return any(k.rpartition(":")[2] in CREDIT_ENGINES for k in store.series_keys(ticker, "dcf"))


def fcf_yield(
    store: KernelStore, ticker: str, as_of: dt.date
) -> tuple[sqlite3.Row | None, int | None, str | None]:
    """Trailing four-quarter free cash flow (a reported-fact calculation) / market cap. Not
    calculated for a lender."""
    if is_lender(store, ticker):
        return None, None, "not_meaningful_for_a_lender"
    got, fact_id, gap = _ttm_vs_cap(
        store, ticker, as_of, "fin:net_cash_from_operating", "ttm_free_cash_flow@1",
        "no_fx_for_fcf", "no_ttm_free_cash_flow",
    )  # fmt: skip
    if got is None:
        return None, fact_id, gap
    cap, fid, period, fcf, fx = got
    row = _save(
        store, ticker, "fcf_yield", as_of.isoformat(), fcf / float(cap["value"]), "ratio",
        [f"[f:{fid}]", _cite(cap), *fx],
        "trailing four-quarter free cash flow / market capitalization", period,
    )  # fmt: skip
    return row, fid, None


def price_to_sales(
    store: KernelStore, ticker: str, as_of: dt.date
) -> tuple[sqlite3.Row | None, str | None]:
    """Market capitalization / trailing four-quarter revenue (a reported-fact calculation)."""
    got, _, gap = _ttm_vs_cap(
        store, ticker, as_of, "fin:revenue", "ttm_revenue@1",
        "no_fx_for_revenue", "no_ttm_revenue", positive=True,
    )  # fmt: skip
    if got is None:
        return None, gap
    cap, fid, period, sales, fx = got
    row = _save(
        store, ticker, "price_to_sales", as_of.isoformat(), float(cap["value"]) / sales, "x",
        [_cite(cap), f"[f:{fid}]", *fx],
        "market capitalization / trailing four-quarter revenue", period,
    )  # fmt: skip
    return row, None


save = _save  # kernel.chain stores its group figures the same way


def _month_ends(prices: Sequence[sqlite3.Row]) -> list[sqlite3.Row]:
    by_month: dict[str, sqlite3.Row] = {}
    for row in prices:
        by_month[str(row["observed_on"])[:7]] = row
    return [by_month[m] for m in sorted(by_month)]


def _split_adjusted(
    store: KernelStore, ticker: str, shares: Sequence[ResolvedFact], ratio: float
) -> list[tuple[ResolvedFact, float]]:
    """Each diluted share count (oldest first) with the split factor that puts it on the basis
    of the stored closes, which the publisher restates for every split. A filing restates only
    the earlier periods it repeats, so a count from before a split may carry it already: of the
    factors its later splits allow, the one that lands nearest the next newer count is right.
    The newest count is held against the market cap's own share count."""
    splits = market.splits(store, ticker)
    newer: float | None = None
    if cap := store.series(f"market_cap:{ticker}", latest_only=True):
        price = _latest(store, f"price:{ticker}", str(cap[0]["observed_on"]))
        if price is not None and cap[0]["value"]:
            newer = float(cap[0]["value"]) / float(price["value"]) * ratio
    out: list[tuple[ResolvedFact, float]] = []
    for fact in reversed(shares):
        count, factors = float(fact.value or 0.0), [1.0]
        for day, split in reversed(splits):
            if day > fact.period_end:
                factors.append(factors[-1] * split)
        factor = factors[-1]
        if newer is not None:
            distance = {f: abs(math.log(count * f / newer)) for f in factors}
            factor = min(factors, key=distance.__getitem__)
        newer = count * factor
        out.append((fact, factor))
    return out[::-1]


def trailing_pe(
    store: KernelStore, ticker: str, as_of: dt.date
) -> tuple[dict[str, sqlite3.Row], str | None]:
    """GAAP trailing P/E (four quarters of net income / latest diluted shares, on the closes'
    split basis) and where today sits among the month-ends of the last five years."""
    day = as_of.isoformat()
    income = calc.series(store, ticker, "fin:net_income")
    shares = sorted(
        (
            f
            for f in calc.series(store, ticker, "fin:weighted_avg_shares_diluted").values()
            if ((f.period_type or "").startswith("Q") or f.period_type == "FY")
            and (f.value or 0) > 0
        ),
        key=lambda f: (f.period_end, (f.period_type or "").startswith("Q")),
    )
    price = _latest(store, f"price:{ticker}", day)
    if price is None or not shares:
        return {}, "no_price" if price is None else "no_diluted_shares"
    quote_ccy = str(price["currency"] or "USD")
    quarterly = [f for (_, k), f in income.items() if (k or "").startswith("Q")]
    if not quarterly:
        return {}, "no_positive_ttm_earnings"
    reporting = {str(f.currency or f.unit) for f in quarterly if f.currency or f.unit}
    if len(reporting) != 1:
        return {}, "reported_currency_differs_from_quote"
    rep_ccy = next(iter(reporting))
    if rep_ccy == quote_ccy:
        ratio: float | None = 1.0
    elif quote_ccy == "USD":
        ratio = issuers.adr_ratio(ticker)
    elif "." in ticker or issuers.profile(ticker).get("listing") == "ordinary":
        ratio = issuers.adr_ratio(ticker) or 1.0
    else:
        ratio = issuers.adr_ratio(ticker)
    if ratio is None:
        return {}, "reported_currency_differs_from_quote"
    if rep_ccy != quote_ccy and market.to_currency(store, 1.0, rep_ccy, quote_ccy, day) is None:
        return {}, "no_fx_for_earnings"
    counts = _split_adjusted(store, ticker, shares, ratio)

    def eps_at(moment: str) -> tuple[float, list[str], float] | None:
        visible = [
            p
            for (p, kind) in income
            if (kind or "").startswith("Q")
            and (dt.date.fromisoformat(p) + dt.timedelta(days=LAG_DAYS)).isoformat() <= moment
        ]
        if not visible:
            return None
        window = calc.ttm_window(income, max(visible))
        held = [c for c in counts if c[0].period_end <= max(visible)]
        if window is None or not held:
            return None
        count, factor = held[-1]
        total = sum(float(f.value or 0.0) for f in window)
        per_traded_rep = (total / (float(count.value or 1.0) * factor)) * ratio
        converted = market.to_currency(store, per_traded_rep, rep_ccy, quote_ccy, moment)
        if converted is None:
            return None
        cites = [f.cite for f in (*window, count)] + (
            [f"[s:{converted[1]}]"] if converted[1] is not None else []
        )
        return converted[0], cites, factor

    start = dt.date(as_of.year - PERCENTILE_YEARS, as_of.month, 1).isoformat()
    history: list[tuple[float, str]] = []
    for row in _month_ends(store.series(f"price:{ticker}", start=start, end=day)):
        eps = eps_at(str(row["observed_on"]))
        if eps and eps[0] > 0:
            history.append((float(row["value"]) / eps[0], str(row["observed_on"])))
    now = eps_at(day)
    if now is None:
        return {}, "incomplete_four_quarter_earnings"
    if now[0] <= 0:
        return {}, "no_positive_ttm_earnings"
    pe = float(price["value"]) / now[0]
    formula = (
        "price / (four quarters of GAAP net income / latest diluted shares)"
        if rep_ccy == quote_ccy
        else "price / (four quarters of GAAP net income per traded share, converted to the quote currency)"
    )
    extra: dict[str, Any] = (
        {} if rep_ccy == quote_ccy else {"reporting_currency": rep_ccy, "adr_ratio": ratio}
    )
    if now[2] != 1.0:  # the cited share count is from before a split
        extra["split_factor"] = now[2]
    out = {
        "trailing_pe": _save(
            store,
            ticker,
            "trailing_pe",
            day,
            pe,
            "x",
            [_cite(price), *now[1]],
            formula,
            **extra,
        ),
    }
    if len(history) >= 24:
        share = sum(1 for h, _ in history if h <= pe) / len(history)
        out["trailing_pe_percentile"] = _save(
            store,
            ticker,
            "trailing_pe_percentile",
            day,
            share,
            "ratio",
            [_cite(out["trailing_pe"])],
            f"share of {len(history)} month-ends since {start[:4]} with a trailing P/E at or below today's",
            months=len(history),
            low=min(history)[0],
            low_on=min(history)[1],
            high=max(history)[0],
            high_on=max(history)[1],
            median=statistics.median(h for h, _ in history),
            first_month=history[0][1],
            last_month=history[-1][1],
            method=PERCENTILE_METHOD,
            split_basis=[[d, f] for d, f in market.splits(store, ticker) if start <= d <= day],
        )
    return out, None if len(history) >= 24 else "short_multiple_history"


def compute(store: KernelStore, ticker: str, as_of: dt.date) -> Valuation:
    ticker = issuers.kernel_ticker(ticker)
    result = Valuation(ticker, as_of.isoformat())
    rows, gap = forward(store, ticker, as_of)
    result.rows.update(rows)
    if gap:
        result.gaps.append(f"forward P/E: {gap}")
    fcf, _, gap = fcf_yield(store, ticker, as_of)
    if fcf is not None:
        result.rows["fcf_yield"] = fcf
    if gap:
        result.gaps.append(f"FCF yield: {gap}")
    ps, _ = price_to_sales(store, ticker, as_of)
    if ps is not None:
        result.rows["price_to_sales"] = ps
    rows, gap = trailing_pe(store, ticker, as_of)
    result.rows.update(rows)
    if gap:
        result.gaps.append(f"trailing P/E percentile: {gap}")
    _add_peers(store, ticker, result, as_of)
    run = dcf.latest(store, ticker, result.as_of)
    price = result.rows.get("price")
    withheld = dcf_withheld_reason(store, ticker, run)
    if withheld is not None:
        result.gaps.append(f"DCF: {withheld}")
        return result
    review = dcf.review_state(store, run, result.as_of) if run is not None else None
    if review is not None:
        result.review = review.note
        price = price if review.price is not None else None  # an old one, or another currency
    if run is not None and price is not None and float(run["value"]) > 0:
        result.rows["dcf"] = run
        result.rows["dcf_upside"] = _save(
            store,
            ticker,
            "dcf_upside",
            result.as_of,
            float(run["value"]) / float(price["value"]) - 1,
            "ratio",
            [_cite(run), _cite(price)],
            "DCF value per share / price - 1 (positive: the DCF is above the price)",
        )
        _add_dcf_details(store, ticker, result, run, price)
    elif run is None:
        result.gaps.append("DCF: none stored")
    else:
        why = "DCF value not positive"
        if price is None:
            why = review.why if review is not None else "no price"
        if float(run["value"]) > 0:
            result.rows["dcf"] = run  # shown with its review note, without an upside
        result.gaps.append(f"DCF upside: {why}")
    return result


def dcf_withheld_reason(store: KernelStore, ticker: str, run: sqlite3.Row | None) -> str | None:
    """Withhold ungraded or non-cleared driver DCFs (and any non-cleared graded DCF) from briefs."""
    if run is None:
        return None
    from kernel import dcf_drivers, dcf_judge

    detail = json.loads(run["detail_json"] or "{}")
    engine = str(detail.get("engine") or "")
    if dcf_judge.is_run_cleared(store, ticker, int(run["id"])):
        return None
    for job in (dcf_judge.JOB, dcf_judge.RUN_JOB):
        held = dcf_judge.standing(store, ticker, job=job)
        if held is not None and held.valid and held.result != "cleared":
            return f"withheld ({held.result})"
    if engine in dcf_drivers.ENGINES:
        return "withheld (ungraded)"
    return None


def _add_peers(store: KernelStore, ticker: str, result: Valuation, as_of: dt.date) -> None:
    """The median forward P/E of the curated peers, naming who is in it and who had no figure.
    With fewer than ``MIN_PEERS`` the row holds no value."""
    group = peer_set(ticker)
    if not group["median"]:
        result.gaps.append("peer forward P/E: no peers chosen")
        return
    found = {p: forward(store, p, as_of)[0].get("forward_pe") for p in group["median"]}
    result.peers = [row for row in found.values() if row is not None]
    beside = {p["ticker"]: p["reason"] for p in group["shown"]}
    for name in beside:
        if row := forward(store, name, as_of)[0].get("forward_pe"):
            result.shown.append(row)
    enough = len(result.peers) >= MIN_PEERS
    extra: dict[str, Any] = {} if enough else {"reason": "too_few_peers"}
    if group["basis"]:
        extra["basis"] = group["basis"]
    if beside:
        extra["shown"] = beside
    result.rows["peer_median"] = _save(
        store,
        ticker,
        "peer_forward_pe_median",
        result.as_of,
        median(float(p["value"]) for p in result.peers) if enough else None,
        "x",
        [_cite(p) for p in result.peers],
        "median forward P/E of the peers on their aligned years",
        used=[p for p, row in found.items() if row is not None],
        missing=[p for p, row in found.items() if row is None],
        **extra,
    )
    if not enough:
        result.gaps.append("peer forward P/E: fewer than three peers have a stored multiple")


_TERMINAL_ROWS = (
    ("implied_g", "ratio", "terminal growth for ever that the DCF exit multiple implies"),
    ("fade_low", "x", "lowest DCF exit multiple that a fade to long-run growth supports"),
    ("fade_high", "x", "highest DCF exit multiple that a fade to long-run growth supports"),
)


def _add_terminal_checks(
    store: KernelStore, ticker: str, result: Valuation, run: sqlite3.Row, detail: dict[str, Any]
) -> None:
    """What the run's exit multiple assumes (``dcf.terminal_checks``), as cited rows beside its
    value. They read the stored run and change nothing in it."""
    found = dcf.terminal_checks(detail)
    if found is None:
        return
    for name, unit, formula in _TERMINAL_ROWS:
        if found[name] is None:
            continue
        result.rows[f"dcf_{name}"] = _save(
            store, ticker, f"dcf_{name}", result.as_of, float(found[name]), unit,
            [_cite(run)], formula, assumed=found["assumed"],
            check=found["implied_g_check" if name == "implied_g" else "fade_check"],
        )  # fmt: skip
    if found["implied_g"] is None or found["fade_low"] is None:
        result.gaps.append("DCF terminal check: the run's terminal profit or rates give none")


_LEVER_UNITS = {"pct": "ratio", "turns": "x"}


def _add_dcf_details(
    store: KernelStore, ticker: str, result: Valuation, run: sqlite3.Row, price: sqlite3.Row
) -> None:
    """Expose stored DCF bull/bear values and price-implied reverse-DCF levers as cited rows."""
    detail: dict[str, Any] = json.loads(run["detail_json"] or "{}")
    _add_terminal_checks(store, ticker, result, run, detail)
    scenarios: dict[str, Any] = detail.get("scenarios") or {}
    for which in ("bull", "bear"):
        entry: dict[str, Any] = scenarios.get(which) or {}
        val = entry.get("value_per_share")
        if isinstance(val, (int, float)) and val > 0:
            result.rows[f"dcf_{which}"] = _save(
                store, ticker, f"dcf_{which}", result.as_of, float(val), "per_share",
                [_cite(run)], f"DCF {which} scenario value per share",
            )  # fmt: skip
    levers = detail.get("levers") or ()
    if detail.get("engine") and isinstance(detail.get("inputs"), dict):
        with contextlib.suppress(dcf.DcfError):
            levers = dcf.run(detail["engine"], detail["inputs"], float(price["value"]), full=False)[
                "levers"
            ]
    for lv in levers:
        lid, base_val, imp_val = lv.get("id"), lv.get("base_value"), lv.get("implied_value")
        if lv.get("status") != "solved" or not lid or base_val is None or imp_val is None:
            continue
        unit = _LEVER_UNITS.get(lv.get("unit", ""), str(lv.get("unit", "")))
        label = str(lv.get("label") or lid)
        result.rows[f"dcf_base_{lid}"] = _save(
            store, ticker, f"dcf_base_{lid}", result.as_of, float(base_val), unit,
            [_cite(run)], f"DCF base {label}", label=label,
        )  # fmt: skip
        result.rows[f"dcf_implied_{lid}"] = _save(
            store, ticker, f"dcf_implied_{lid}", result.as_of, float(imp_val), unit,
            [_cite(price), _cite(run)], f"Price-implied {label} in reverse DCF", label=label,
        )  # fmt: skip


def engine_name(engine: str) -> str:
    """A DCF engine's name in prose."""
    if engine.endswith("_sotp"):
        return "sum-of-the-parts"
    if engine in ENGINE_NAMES:
        return ENGINE_NAMES[engine]
    if engine.startswith("driver:"):
        kind = engine.removeprefix("driver:").replace("_", " ")
        return f"{kind} driver"
    return engine.replace("_", " ")


def _pct(value: float) -> str:
    return f"{abs(value) * 100:.1f}%"


def _terminal_lines(v: Valuation) -> list[str]:
    """The checks of the DCF's exit multiple in words; the value itself stands."""
    r, out = v.rows, list[str]()
    if "dcf_implied_g" in r:
        over = json.loads(r["dcf_implied_g"]["detail_json"])["check"] == "REVIEW"
        out.append(
            f"Its exit multiple needs growth for ever of {r['dcf_implied_g']['value'] * 100:.1f}% "
            f"{v.cite('dcf_implied_g')}, {'above' if over else 'not above'} its risk-free rate"
            f"{', so review it' if over else ''}."
        )
    if "dcf_fade_low" in r and "dcf_fade_high" in r:
        out_of = json.loads(r["dcf_fade_low"]["detail_json"])["check"] == "REVIEW"
        out.append(
            f"A fade to long-run growth supports {r['dcf_fade_low']['value']:.1f}x "
            f"{v.cite('dcf_fade_low')} to {r['dcf_fade_high']['value']:.1f}x "
            f"{v.cite('dcf_fade_high')}, and the exit multiple is "
            f"{'outside' if out_of else 'inside'} that range."
        )
    return out


def line(store: KernelStore, ticker: str, as_of: dt.date, latest_filed: str | None = None) -> str:
    """The dated valuation section. Every figure cites the row it states."""
    v = compute(store, ticker, as_of)
    ticker, r = v.ticker, v.rows
    published = sorted({str(r[k]["publisher"]) for k in ("price", "eps") if k in r})
    names = ", ".join(PUBLISHERS.get(p, p) for p in published) or "none stored"
    out = [
        HEADING,
        f"Valuation as of {v.as_of}: prices and consensus are third-party ({names}); "
        "multiples are derived from reported figures and consensus, and consensus EPS is as "
        "published, usually adjusted rather than GAAP.",
    ]
    if "forward_pe" in r:
        eps, end, price = r["eps"], str(r["forward_pe"]["period_end"]), r["price"]
        out.append(
            f"{ticker} trades at {price['value']:.2f} {price['currency'] or ''} "
            f"(price of {price['observed_on']}) {v.cite('price')}, "
            f"{r['forward_pe']['value']:.1f}x consensus EPS of {eps['value']:.2f} "
            f"{eps['currency'] or ''} for the fiscal year ending {end} (estimate of "
            f"{eps['observed_on']}) {v.cite('eps')} {v.cite('forward_pe')}."
        )
    if "eps_revision_90d" in r:
        moved = r["eps_revision_90d"]["value"]
        text = (
            f"Over 90 days that estimate {'rose' if moved >= 0 else 'fell'} "
            f"{_pct(moved)} {v.cite('eps_revision_90d')}"
        )
        if "forward_pe_90d_change" in r:
            change = r["forward_pe_90d_change"]["value"]
            text += (
                f" and the multiple {'expanded' if change >= 0 else 'contracted'} by "
                f"{abs(change):.1f}x {v.cite('forward_pe_90d_change')}"
            )
        out.append(text + ".")
    if "peer_median" in r and r["peer_median"]["value"] is not None:
        listed, beside = (
            ", ".join(f"{p['ticker']} {p['value']:.1f}x {_cite(p)}" for p in rows)
            for rows in (v.peers, v.shown)
        )
        out.append(
            f"Peers on their aligned years: median {r['peer_median']['value']:.1f}x "
            f"{v.cite('peer_median')} ({listed})."
        )
        if beside:
            out.append(f"Shown beside that median, not in it: {beside}.")
    if "fcf_yield" in r:
        out.append(
            f"The free-cash-flow yield on trailing four quarters is "
            f"{float(r['fcf_yield']['value']) * 100:.1f}% {v.cite('fcf_yield')}."
        )
    if "trailing_pe" in r:
        text = f"On GAAP earnings the trailing P/E is {r['trailing_pe']['value']:.1f}x {v.cite('trailing_pe')}"
        if "trailing_pe_percentile" in r:
            text += (
                f", at or above {_pct(r['trailing_pe_percentile']['value'])} of month-ends "
                f"over the last five years {v.cite('trailing_pe_percentile')}"
            )
        out.append(text + ".")
    if "dcf" in r:
        run, against = r["dcf"], ""
        if "dcf_upside" in r:
            upside = r["dcf_upside"]["value"]
            against = (
                f", {_pct(upside)} {'above' if upside >= 0 else 'below'} the price "
                f"{v.cite('dcf_upside')}"
            )
        set_on = dcf.inputs_as_of(run)
        stale = latest_filed is not None and set_on < latest_filed[:10]
        engine = engine_name(json.loads(run["detail_json"] or "{}").get("engine", "dcf"))
        priced = f", repriced {run['observed_on']}" if str(run["observed_on"]) != set_on else ""
        out.append(
            f"{f'{v.review}. ' if v.review else ''}The latest DCF ({engine}, assumptions set {set_on}{priced}"
            f"{', before the latest print, so stale' if stale else ''}) values the share at "
            f"{run['value']:.2f} {v.cite('dcf')}{against}."
        )
        out += _terminal_lines(v)
    if v.gaps:
        out.append("Not calculated: " + "; ".join(g.replace("_", " ") for g in v.gaps) + ".")
    return "\n".join(out[:1]) + "\n" + " ".join(out[1:])


def with_line(body: str, section: str) -> str:
    """``body`` with its valuation section replaced by ``section`` (appended when absent)."""
    found = HEADING_RE.search(body)
    head = body[: found.start()] if found else body
    rest = body[found.end() :] if found else ""
    tail = rest[rest.find("\n## ") :] if found and "\n## " in rest else ""
    return head.rstrip() + "\n\n" + section.strip() + "\n" + tail


def section(store: KernelStore, ticker: str, period_end: str, as_of: dt.date) -> str:
    """The valuation section for an artifact about ``period_end``: a DCF dated before that
    quarter's latest filing is flagged stale."""
    issuer_id = store.issuer_id(ticker)
    docs = store.period_documents(issuer_id, period_end) if issuer_id is not None else []
    filed = max((str(d["filed_at"] or "") for d in docs), default="") or None
    return line(store, ticker, as_of, filed)


def stamp(
    store: KernelStore,
    kind: str,
    ticker: str,
    period_end: str,
    as_of: dt.date,
    verdict_period: str | None = None,
) -> artifacts.SaveResult:
    """Re-issue the latest ``kind`` artifact with today's valuation section, through the gate.
    The new row supersedes the old one; an unchanged body is reused. No writer is asked, so a body
    from before the currency check has its wrong labels corrected in code: the result and the new
    row list each one, and the superseded row keeps the old words."""
    issuer_id = store.issuer_id(ticker)
    rows = (
        [r for r in store.artifacts_for(issuer_id, kind) if str(r["period_end"])[:10] == period_end]
        if issuer_id
        else []
    )
    if not rows:
        return artifacts.SaveResult(
            False, failures=[artifacts.GateFailure(ticker, "", f"no {kind} for {period_end}")]
        )
    last = store.artifact_by_id(max(int(r["id"]) for r in rows))
    assert last is not None
    body = with_line(str(last["body_md"]), section(store, ticker, period_end, as_of))
    return artifacts.save(
        store,
        kind=kind,
        ticker=ticker,
        period_end=period_end,
        body_md=body,
        input_sha256=artifacts.input_hash([str(last["input_sha256"]), body]),
        model=last["model"],
        prompt_version=last["prompt_version"],
        thesis=thesis.get(ticker),
        verdict_period=verdict_period,
    )
