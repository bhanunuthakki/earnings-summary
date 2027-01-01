"""``market.*``: dated third-party observations (prices, consensus, FX) into ``series``.

The publisher is Yahoo Finance through ``yfinance``, an unofficial API. Every row carries its
class (``kind``), publisher and date; none of it is company-reported, so it never enters
``facts``. Each consensus row keeps the currency the publisher states for its own table: Yahoo
gives NVO's estimates in DKK while the ADR trades in USD, so a multiple converts first.
A failed name is reported and skipped; it never stops the others.

A daily close row (``price:<T>``) keeps the plain close in ``value``, the cash dividend that
went ex that day in ``dividend`` and the publisher's adjusted close as of the capture in
``adj_close``. Return, volatility and correlation math reads ``adjusted``: the close rebased
by every later dividend (the publisher's own rule), so the series stays consistent however the
rows were captured. Multiples and DCF prices read the plain close.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import sqlite3
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, NamedTuple, Protocol, cast

from kernel import facts, issuers, roster
from kernel.store import KernelStore

PUBLISHER = "yahoo_finance"
HISTORY_YEARS = 5
PEER_HISTORY_DAYS = 120
SAME_END_DAYS = 35  # two dates this close name one fiscal year end (52/53-week years drift)
CONSENSUS_WINDOW_DAYS = 7  # an estimate the newest syncs no longer publish is not current
# A published surprise past this share whose "actual" is the issuer's own GAAP figure compares
# GAAP with an adjusted estimate: the miss or beat is the adjustments, not the quarter.
MIXED_BASIS = "gaap_actual_vs_adjusted_estimate"
MIXED_BASIS_SURPRISE_PCT, MIXED_BASIS_EPS = 30.0, 0.02
# A fourth quarter taken from the year carries the cent rounding of four figures and the
# publisher's (0.025 at worst), and share counts that moved in the year, which grow with the EPS.
DERIVED_EPS, DERIVED_EPS_SHARE = 0.03, 0.005
# A published year-ago or estimated revenue this close to a reported year's is that year's.
SAME_REVENUE_SHARE = 0.02
CLOSED_YEAR = "year_already_reported"
# How far a mean estimate may sit outside the publisher's own range, and from its own current
# trend value, before the row contradicts itself. Sound rows agree with their trend within 2%.
ESTIMATE_RANGE_SHARE, ESTIMATE_TREND_SHARE, ESTIMATE_ROUNDING = 0.01, 0.05, 0.01
_TREND = {"current": 0, "7daysAgo": 7, "30daysAgo": 30, "60daysAgo": 60, "90daysAgo": 90}


class Bar(NamedTuple):
    day: str
    close: float
    dividend: float = 0.0  # cash dividend per share that went ex this day
    adj_close: float | None = None  # the publisher's dividend-adjusted close, this capture
    split: float = 0.0  # the split ratio that took effect this day, 0 when none


class GaapEps(NamedTuple):
    value: float
    tolerance: float  # how far a published actual may sit from it and still be the same figure


class ConsensusProvider(Protocol):
    """Who publishes the Street estimates ``sync`` stores: the ``estimates`` tables in Yahoo's
    shape (``eps``, ``eps_trend``, ``revenue``, ``surprise``) and the name each row carries."""

    @property
    def publisher(self) -> str: ...
    def estimates(self, ticker: str) -> dict[str, list[dict[str, Any]]]: ...


class Source(Protocol):
    def quote(self, ticker: str) -> dict[str, Any]: ...
    def history(self, ticker: str, start: str) -> list[tuple[str, float]]: ...
    def bars(self, ticker: str, start: str) -> list[Bar]: ...
    def estimates(self, ticker: str) -> dict[str, list[dict[str, Any]]]: ...


@dataclass
class Synced:
    ticker: str
    status: str  # ok | failed
    rows: int = 0
    reasons: list[str] = field(default_factory=list[str])


def _records(frame: object) -> list[dict[str, Any]]:
    """A pandas frame (indexed by period label) as plain records; anything else is empty."""
    to_dict = getattr(frame, "to_dict", None)
    if to_dict is None:
        return []
    table = cast(dict[str, dict[str, Any]], to_dict(orient="index"))
    return [{"period": str(label), **row} for label, row in table.items()]


def _end_dates(handle: Any) -> dict[str, object]:
    """The publisher's own end date per period label. ``yfinance`` leaves it out of its frames,
    so it is read from the payload they came from; without that payload there is none."""
    trend = getattr(getattr(handle, "_analysis", None), "_earnings_trend", None)
    return {str(t.get("period")): t.get("endDate") for t in cast(list[dict[str, Any]], trend or [])}


class Yahoo:
    """The live publisher. Imported lazily so tests and the loop never need the network."""

    publisher = PUBLISHER

    def _ticker(self, ticker: str) -> Any:
        import yfinance

        return yfinance.Ticker(ticker)

    def quote(self, ticker: str) -> dict[str, Any]:
        info = cast(dict[str, Any], self._ticker(ticker).info or {})
        return {
            "price": info.get("regularMarketPrice") or info.get("currentPrice"),
            "currency": info.get("currency"),
            "financial_currency": info.get("financialCurrency"),
            "market_cap": info.get("marketCap"),
            "fiscal_year_end": info.get("nextFiscalYearEnd"),
            "last_fiscal_year_end": info.get("lastFiscalYearEnd"),
            "last_quarter_end": info.get("mostRecentQuarter"),
            "name": info.get("longName") or info.get("shortName"),
        }

    def history(self, ticker: str, start: str) -> list[tuple[str, float]]:
        frame = self._ticker(ticker).history(start=start, auto_adjust=False)
        closes = cast(dict[Any, float], frame["Close"].to_dict()) if len(frame) else {}
        return [(str(day)[:10], float(close)) for day, close in closes.items()]

    def bars(self, ticker: str, start: str) -> list[Bar]:
        frame = self._ticker(ticker).history(start=start, auto_adjust=False, actions=True)
        if not len(frame):
            return []
        columns = {
            name: cast(dict[Any, float], frame[name].to_dict()) if name in frame.columns else {}
            for name in ("Close", "Dividends", "Adj Close", "Stock Splits")
        }
        return [
            Bar(
                str(day)[:10],
                float(close),
                float(columns["Dividends"].get(day) or 0.0),
                _number(columns["Adj Close"].get(day)),
                float(columns["Stock Splits"].get(day) or 0.0),
            )
            for day, close in columns["Close"].items()
        ]

    def estimates(self, ticker: str) -> dict[str, list[dict[str, Any]]]:
        handle = self._ticker(ticker)
        eps, revenue = _records(handle.earnings_estimate), _records(handle.revenue_estimate)
        ends = _end_dates(handle)  # filled by the first frame read
        return {
            "eps": [r | {"endDate": ends.get(r["period"])} for r in eps],
            "eps_trend": _records(handle.eps_trend),
            "revenue": [r | {"endDate": ends.get(r["period"])} for r in revenue],
            "surprise": _records(handle.earnings_history),
        }


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and number != 0.0 else None


def _month_end(day: dt.date, months: int) -> dt.date:
    first = dt.date(day.year + (day.month - 1 + months) // 12, (day.month - 1 + months) % 12 + 1, 1)
    return (first + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)


def _day(value: object) -> dt.date | None:
    """A publisher date, given as an epoch or as ISO text."""
    if isinstance(value, str):
        try:
            return dt.date.fromisoformat(value[:10])
        except ValueError:
            return None
    seconds = _number(value)
    return None if seconds is None else dt.datetime.fromtimestamp(seconds, dt.UTC).date()


def _year_after(end: dt.date) -> dt.date:
    """The fiscal year end one year on. A 52/53-week year that closes in a month's first days
    keeps its day: that month's end would be four weeks late."""
    return end.replace(year=end.year + 1) if end.day < 10 else _month_end(end, 12)


def fiscal_year_ends(
    next_end_epoch: object, last_quarter_epoch: object = None, last_end_epoch: object = None
) -> dict[str, str]:
    """Yahoo's ``0y`` ends at ``nextFiscalYearEnd``, ``+1y`` a year later; ``0q`` is the
    quarter after ``mostRecentQuarter`` and ``+1q`` the one after that (month ends, the form
    ``prebrief`` reads). After a year closes ``nextFiscalYearEnd`` can stay on the closed year
    while the estimates have moved on: a year end that ``lastFiscalYearEnd`` or
    ``mostRecentQuarter`` already reached moves a year ahead."""
    ends: dict[str, str] = {}
    first, last = _day(next_end_epoch), _day(last_quarter_epoch)
    if first is not None:
        reported = max((d for d in (_day(last_end_epoch), last) if d is not None), default=None)
        while reported is not None and (first - reported).days <= SAME_END_DAYS:
            first = _year_after(first)
        ends |= {"0y": first.isoformat(), "+1y": _year_after(first).isoformat()}
    if last is not None:
        closed = last.isoformat()
        ends |= {"0q": facts.months_back(closed, -3), "+1q": facts.months_back(closed, -6)}
    return ends


def _estimate_end(record: Mapping[str, Any], end: str | None) -> str | None:
    """The period end of one estimate row. A fiscal-year row's own ``endDate`` says which year
    it is for; ``end`` (the company's exact date) stays when both name the same year end."""
    stated = _day(record.get("endDate")) if str(record["period"]).endswith("y") else None
    if stated is None or (
        end is not None and abs((stated - dt.date.fromisoformat(end)).days) <= SAME_END_DAYS
    ):
        return end
    return stated.isoformat()


class ReportedYear(NamedTuple):
    """The latest fiscal year with an admitted annual revenue."""

    end: dt.date
    revenue: float
    currency: str


def reported_year(store: KernelStore, ticker: str) -> ReportedYear | None:
    held = [
        f
        for f in facts.get(store, ticker, ["fin:revenue"], period_type="FY").facts
        if f.dims == "{}" and f.value
    ]
    if not held:
        return None
    last = max(held, key=lambda f: f.period_end)
    end = dt.date.fromisoformat(last.period_end)
    return ReportedYear(end, float(last.value or 0.0), last.currency or last.unit or "")


def past_reported_year(
    estimates: Mapping[str, Sequence[Mapping[str, Any]]],
    ends: Mapping[str, str],
    reported: ReportedYear | None,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
    """The estimates and year ends, with no estimate of a coming year under a year the issuer has
    reported. After a print the publisher can keep the closed year's end, its own ``endDate``
    too, on figures that have moved a year on. The revenue row says which year it is for. Its
    year-ago revenue is the reported figure: both years move one on. Its estimate is the reported
    figure: the table has not moved. Where neither is clear (another currency, no revenue row)
    both years are marked ``CLOSED_YEAR``, and ``consensus_rows`` stores them with no value."""
    tables = {key: [dict(r) for r in rows] for key, rows in estimates.items()}
    years = [r for m in ("eps", "revenue") for r in tables.get(m, []) if r["period"] == "0y"]
    named = [e for r in years if (e := _estimate_end(r, ends.get("0y"))) is not None]
    first = dt.date.fromisoformat(min(named)) if named else None
    if reported is None or first is None or (first - reported.end).days > SAME_END_DAYS:
        return tables, dict(ends)

    def off(value: float | None) -> float:
        """How far a published revenue is from the reported one, as a share of it."""
        return math.inf if value is None else abs(value / reported.revenue - 1)

    none: dict[str, Any] = {}
    revenue = next((r for r in tables.get("revenue", []) if r["period"] == "0y"), none)
    average, ago = _number(revenue.get("avg")), _number(revenue.get("yearAgoRevenue"))
    comparable = average is not None and revenue.get("currency") in (None, reported.currency)
    if comparable and ago is not None and off(average) <= SAME_REVENUE_SHARE < off(ago):
        return tables, dict(ends)
    if ago is None:
        moved = comparable and off(average) > SAME_REVENUE_SHARE
    else:
        moved = comparable and off(ago) <= SAME_REVENUE_SHARE and off(ago) < off(average)
    while moved and (first - reported.end).days <= SAME_END_DAYS:
        first = _year_after(first)
    for record in (r for m in ("eps", "revenue") for r in tables.get(m, [])):
        if record["period"] in ("0y", "+1y"):
            record |= {"endDate": None} if moved else {"rejected": CLOSED_YEAR}
    years_on = {"0y": first.isoformat(), "+1y": _year_after(first).isoformat()}
    return tables, dict(ends) | (years_on if moved else {})


def retired_years(
    store: KernelStore,
    ticker: str,
    reported: ReportedYear | None,
    written: Sequence[Mapping[str, Any]],
    day: str,
    captured: str,
) -> list[dict[str, Any]]:
    """A row with no value for each stored estimate of a year the issuer has reported that this
    sync did not write again: every key of the year, because an older one would take the place of
    the one retired. Before ``past_reported_year`` moved the table on, such a row held
    the next year's figure, and ``current_consensus`` would give it for ``CONSENSUS_WINDOW_DAYS``
    more. The old row stays as evidence of what was known on its own day."""
    if reported is None:
        return []
    last = (reported.end + dt.timedelta(days=SAME_END_DAYS)).isoformat()
    fresh = {str(r["series_key"]) for r in written}
    return [
        _row(
            str(held["series_key"]),
            ticker,
            "consensus",
            day,
            None,
            str(held["unit"]),
            currency=held["currency"],
            period_end=end,
            detail={"rejected": CLOSED_YEAR, "published": held["value"], "retires": held["id"]},
            captured_at=captured,
            publisher=str(held["publisher"]),
        )
        for measure in ("eps", "revenue")
        for end, held in _estimates(store, ticker, measure, day)
        if end <= last and held["series_key"] not in fresh
    ]


def _row(
    key: str,
    ticker: str,
    kind: str,
    day: str,
    value: float | None,
    unit: str,
    *,
    publisher: str = PUBLISHER,
    **extra: Any,
) -> dict[str, Any]:
    detail = extra.pop("detail", None)
    return {
        "series_key": key,
        "ticker": ticker,
        "kind": kind,
        "observed_on": day,
        "value": value,
        "unit": unit,
        "currency": extra.pop("currency", None),
        "period_end": extra.pop("period_end", None),
        "publisher": publisher,
        "detail_json": json.dumps(detail, sort_keys=True) if detail else None,
        "captured_at": extra.pop("captured_at"),
        "supersedes_id": None,
        "dividend": extra.pop("dividend", None),
        "adj_close": extra.pop("adj_close", None),
    }


def estimate_fault(avg: float, detail: Mapping[str, Any]) -> str | None:
    """Why an estimate contradicts the rest of its own row, or None. When a year or quarter
    closes the publisher moves its tables to the next one a column at a time, so the mean can
    be for one period while the analyst count, the range or the trend is for another."""
    if detail.get("analysts") == 0:
        return "no_analysts"
    low, high = _number(detail.get("low")), _number(detail.get("high"))
    slack = max(ESTIMATE_RANGE_SHARE * abs(avg), ESTIMATE_ROUNDING)
    if (low is not None and avg < low - slack) or (high is not None and avg > high + slack):
        return "outside_own_range"
    current = _number(cast(dict[str, object], detail.get("trend") or {}).get("0"))
    if current is not None and abs(avg - current) > max(
        ESTIMATE_TREND_SHARE * abs(current), ESTIMATE_ROUNDING
    ):
        return "differs_from_own_trend"
    return None


def consensus_rows(
    ticker: str,
    estimates: Mapping[str, Sequence[Mapping[str, Any]]],
    ends: Mapping[str, str],
    day: str,
    captured: str,
    *,
    publisher: str = PUBLISHER,
    gaap: Callable[[str], GaapEps | None] = lambda _: None,
) -> list[dict[str, Any]]:
    """One row per fiscal year and measure: the mean estimate, with the publisher's own
    currency, analyst count, range and (for EPS) the 7- to 90-day trend. An estimate its own
    row contradicts (``estimate_fault``) is stored with no value, the published figure and the
    reason kept in the detail, so no reader takes it, or the row before it, as current.
    ``gaap`` gives the issuer's reported diluted EPS for a quarter end, to mark a surprise of
    mixed basis."""
    trend = {str(r["period"]): r for r in estimates.get("eps_trend", [])}
    rows: list[dict[str, Any]] = []
    for measure in ("eps", "revenue"):
        for record in estimates.get(measure, []):
            label = str(record["period"])
            avg = _number(record.get("avg"))
            end = _estimate_end(record, ends.get(label))
            if end is None or avg is None:
                continue
            detail: dict[str, Any] = {
                "class": "third_party_consensus",
                "period_label": label,
                "analysts": record.get("numberOfAnalysts"),
                "low": _number(record.get("low")),
                "high": _number(record.get("high")),
                "basis": "as published (often adjusted, not GAAP)" if measure == "eps" else None,
            }
            if measure == "eps" and label in trend:
                detail["trend"] = {
                    str(days): _number(trend[label].get(name)) for name, days in _TREND.items()
                }
            fault = record.get("rejected") or estimate_fault(avg, detail)
            if fault:
                detail |= {"rejected": fault, "published": avg}
            rows.append(
                _row(
                    f"consensus:{ticker}:{measure}{'_q' if label.endswith('q') else ''}:{end}",
                    ticker,
                    "consensus",
                    day,
                    None if fault else avg,
                    "per_share" if measure == "eps" else "amount",
                    currency=record.get("currency"),
                    period_end=end,
                    detail=detail,
                    captured_at=captured,
                    publisher=publisher,
                )
            )
    for record in estimates.get("surprise", []):  # the last four reported quarters
        share = record.get("surprisePercent")
        if isinstance(share, float) and math.isfinite(share):
            quarter = str(record["period"])[:10]
            detail = {
                "class": "third_party_consensus",
                "actual": _number(record.get("epsActual")),
                "estimate": _number(record.get("epsEstimate")),
                "basis": "as published (often adjusted, not GAAP)",
            }
            if mixed_basis(detail["actual"], share * 100, lambda end=quarter: gaap(end)):
                detail |= {"basis": MIXED_BASIS, "basis_mismatch": True}
            rows.append(
                _row(
                    f"surprise:{ticker}:eps_pct:{quarter}",
                    ticker,
                    "consensus",
                    day,
                    share * 100,
                    "percent",
                    period_end=quarter,
                    detail=detail,
                    captured_at=captured,
                    publisher=publisher,
                )
            )
    return rows


def splits(store: KernelStore, ticker: str) -> list[tuple[str, float]]:
    """The stock splits stored with the closes, (day, ratio), oldest first."""
    found = [
        (str(r["observed_on"]), _number(json.loads(r["detail_json"]).get("split")))
        for r in store.series(f"price:{ticker}")
        if r["detail_json"]
    ]
    return [(day, ratio) for day, ratio in found if ratio is not None and ratio > 0]


def gaap_eps(store: KernelStore, ticker: str, quarter: str) -> GaapEps | None:
    """The issuer's reported diluted EPS for the quarter a publisher dates ``quarter``. An
    issuer states no fourth quarter of its own: that one is the year less its other three
    quarters, good for the ``mixed_basis`` check only and never stored."""
    day = dt.date.fromisoformat(quarter[:10])

    def distance(fact: facts.ResolvedFact) -> int:
        return abs((dt.date.fromisoformat(fact.period_end) - day).days)

    held = [
        f
        for f in facts.get(store, ticker, ["fin:eps_diluted"]).facts
        if f.dims == "{}" and f.value is not None
    ]
    quarters = [f for f in held if (f.period_type or "").startswith("Q")]
    if stated := [f for f in quarters if distance(f) <= SAME_END_DAYS]:
        return GaapEps(float(min(stated, key=distance).value or 0.0), MIXED_BASIS_EPS)
    years = [f for f in held if f.period_type == "FY" and distance(f) <= SAME_END_DAYS]
    return _fourth_quarter_eps(store, ticker, min(years, key=distance), quarters) if years else None


def _fourth_quarter_eps(
    store: KernelStore,
    ticker: str,
    year: facts.ResolvedFact,
    quarters: Sequence[facts.ResolvedFact],
) -> GaapEps | None:
    """The year's EPS less its first three quarters. None when one is missing, or after a split
    since the year began: a later filing restates some of the four figures and not the others."""
    end = dt.date.fromisoformat(year.period_end)
    first = [
        f
        for f in quarters
        if f.unit == year.unit and 60 <= (end - dt.date.fromisoformat(f.period_end)).days <= 300
    ]
    began = (end - dt.timedelta(days=371)).isoformat()  # a 53-week year
    if len(first) != 3 or any(split_day > began for split_day, _ in splits(store, ticker)):
        return None
    total = float(year.value or 0.0)
    return GaapEps(
        total - sum(float(f.value or 0.0) for f in first),
        DERIVED_EPS + DERIVED_EPS_SHARE * abs(total),
    )


def mixed_basis(
    actual: object, surprise_pct: float, reported: Callable[[], GaapEps | None]
) -> bool:
    """True when a large published EPS surprise sets the GAAP ``reported`` figure against an
    adjusted estimate (``MIXED_BASIS``). ``reported`` is asked for only when it can matter."""
    stated = _number(actual)
    if stated is None or abs(surprise_pct) <= MIXED_BASIS_SURPRISE_PCT:
        return False
    gaap = reported()
    return gaap is not None and abs(stated - gaap.value) <= gaap.tolerance + 1e-9


def _estimates(
    store: KernelStore, ticker: str, measure: str, on: str
) -> Iterator[tuple[str, sqlite3.Row]]:
    """The year end and the latest row of each usable ``measure`` key, newest observation first.
    A key the newest syncs stopped writing is left out. A row stored before ``estimate_fault``
    was asked at the sync is checked here."""
    ticker = issuers.kernel_ticker(ticker)
    latest = {
        key: found[0]
        for key in store.series_keys(ticker, "consensus")
        if key.startswith(f"consensus:{ticker}:")
        and (found := store.series(key, end=on, latest_only=True))
    }
    if not latest:
        return
    newest = dt.date.fromisoformat(max(str(row["observed_on"]) for row in latest.values()))
    floor = (newest - dt.timedelta(days=CONSENSUS_WINDOW_DAYS)).isoformat()
    for key, row in sorted(
        latest.items(),
        key=lambda item: (item[1]["observed_on"], item[1]["captured_at"], item[1]["id"]),
        reverse=True,
    ):
        head, _, end = key.rpartition(":")
        if head != f"consensus:{ticker}:{measure}" or row["value"] is None:
            continue
        if estimate_fault(float(row["value"]), json.loads(row["detail_json"] or "{}")):
            continue
        if str(row["observed_on"]) >= floor:
            yield end, row


def current_consensus(
    store: KernelStore, ticker: str, measure: str, on: str
) -> dict[str, sqlite3.Row]:
    """The latest ``measure`` estimate per fiscal year end, as known on ``on``. Of two keys for
    one year end (a corrected or drifted 52/53-week date) the newest observation wins."""
    out: dict[str, sqlite3.Row] = {}
    for end, row in _estimates(store, ticker, measure, on):
        day = dt.date.fromisoformat(end)
        if all(abs((day - dt.date.fromisoformat(held)).days) > SAME_END_DAYS for held in out):
            out[end] = row
    return dict(sorted(out.items()))


def sync(
    store: KernelStore,
    ticker: str,
    source: Source,
    *,
    today: dt.date,
    peer: bool = False,
    consensus: ConsensusProvider | None = None,
) -> Synced:
    """Store today's quote and consensus and the closes the store lacks. A peer keeps only
    recent closes; a followed name keeps five years for its own multiple history. The last
    stored day is read again, so an intraday quote is replaced by the close (a later capture
    of the same day wins); an unchanged value is not stored twice. The publisher's name fills
    in for a kernel issuer that has none. The estimates come from ``consensus`` when given,
    else from ``source``."""
    ticker = issuers.kernel_ticker(ticker)
    if not peer:  # a peer is named by the packaged peer file of a listed company
        roster.require(store, ticker, roster.PRICES)
    day0 = today.isoformat()
    captured = dt.datetime.now(dt.UTC).isoformat(timespec="microseconds")
    result = Synced(ticker, "ok")
    try:
        quote = source.quote(ticker)
        estimates = (consensus or source).estimates(ticker)
        floor = today - dt.timedelta(days=PEER_HISTORY_DAYS if peer else 366 * HISTORY_YEARS)
        bars = fetch_bars(store, ticker, source, floor.isoformat())
    except Exception as error:  # an unofficial API: any failure is this name's alone
        return Synced(ticker, "failed", reasons=[f"fetch_failed:{type(error).__name__}"])
    currency = str(quote.get("currency") or "") or None
    rows = bar_rows(store, ticker, bars, currency=currency, captured=captured)
    price = _number(quote.get("price"))
    if price is not None and not any(b.day == day0 for b in bars):
        rows.append(
            _row(
                f"price:{ticker}",
                ticker,
                "price",
                day0,
                price,
                "per_share",
                currency=currency,
                captured_at=captured,
            )
        )
    cap = _number(quote.get("market_cap"))
    if cap is not None:
        rows.append(
            _row(
                f"market_cap:{ticker}",
                ticker,
                "price",
                day0,
                cap,
                "amount",
                currency=currency,
                captured_at=captured,
            )
        )
    ends = fiscal_year_ends(
        quote.get("fiscal_year_end"),
        quote.get("last_quarter_end"),
        quote.get("last_fiscal_year_end"),
    )
    if "0y" not in ends:
        result.reasons.append("no_fiscal_year_end")
    reported = reported_year(store, ticker)
    estimates, ends = past_reported_year(estimates, ends, reported)
    street = consensus_rows(
        ticker,
        estimates,
        ends,
        day0,
        captured,
        publisher=consensus.publisher if consensus else PUBLISHER,
        gaap=lambda quarter: gaap_eps(store, ticker, quarter),
    )
    result.reasons += [
        f"estimate_rejected:{r['series_key']}:{json.loads(r['detail_json'])['rejected']}"
        for r in street
        if r["value"] is None
    ]
    retired = retired_years(store, ticker, reported, street, day0, captured)
    result.reasons += [f"estimate_retired:{r['series_key']}:{CLOSED_YEAR}" for r in retired]
    rows += street + retired
    currencies = {str(r["currency"]) for r in rows if r["currency"]}
    financial = str(quote.get("financial_currency") or "")
    currencies |= {financial} if financial else set()
    for other in sorted(currencies - {"USD"}):
        rate = fx_rate(source, other)
        if rate is not None:
            rows.append(
                _row(
                    f"fx:{other}USD",
                    "FX",
                    "fx",
                    day0,
                    rate,
                    "USD per unit",
                    currency=other,
                    captured_at=captured,
                )
            )
        else:
            result.reasons.append(f"no_fx:{other}")
    result.rows = len(store.add_series([r for r in rows if _changed(store, r)]))
    if quote.get("name") and (issuer_id := store.issuer_id(ticker)) is not None:
        store.set_issuer_name(issuer_id, str(quote["name"]))
    return result


def fetch_bars(
    store: KernelStore, ticker: str, source: Source, floor: str, need: str | None = None
) -> list[Bar]:
    """The publisher's bars from the last stored day (read again, so an intraday quote gives way
    to the close). From ``floor`` instead when nothing is stored, when the first stored day is
    later than ``need``, or when the stored closes carry no dividends yet (the schema v6
    backfill). A new split re-bases every earlier close, so the window is fetched again."""
    stored = store.series(f"price:{ticker}", start=floor)
    if not stored:
        return source.bars(ticker, floor)
    filled = [str(r["observed_on"]) for r in stored if r["dividend"] is not None]
    first = dt.date.fromisoformat(str(stored[0]["observed_on"]))
    if (
        (need is not None and first.isoformat() > need)
        or not filled
        or filled[0] > (first + dt.timedelta(days=7)).isoformat()
    ):
        return source.bars(ticker, floor)
    start = str(stored[-1]["observed_on"])
    split_days = {
        str(r["observed_on"]) for r in stored if "split" in json.loads(r["detail_json"] or "{}")
    }
    bars = source.bars(ticker, start)
    if any(b.split and b.day not in split_days for b in bars):
        bars = source.bars(ticker, floor)
    return bars


def bar_rows(
    store: KernelStore,
    ticker: str,
    bars: Sequence[Bar],
    *,
    currency: str | None,
    captured: str,
    publisher: str = PUBLISHER,
) -> list[dict[str, Any]]:
    """Rows for the bars whose close or dividend the store does not already hold."""
    if not bars:
        return []
    held = {
        str(r["observed_on"]): r
        for r in store.series(f"price:{ticker}", start=min(b.day for b in bars))
    }
    rows: list[dict[str, Any]] = []
    for bar in bars:
        if _number(bar.close) is None or bar.close < 0:
            continue
        have = held.get(bar.day)
        if have is not None and have["value"] == bar.close and have["dividend"] == bar.dividend:
            continue
        row = _row(
            f"price:{ticker}",
            ticker,
            "price",
            bar.day,
            bar.close,
            "per_share",
            currency=currency,
            captured_at=captured,
            dividend=bar.dividend,
            adj_close=bar.adj_close,
            detail={"split": bar.split} if bar.split else None,
            publisher=publisher,
        )
        rows.append(row)
    return rows


_HISTORIES: ContextVar[dict[tuple[str, str], list[tuple[str, float]]] | None] = ContextVar(
    "price_histories", default=None
)


@contextmanager
def one_history() -> Generator[None]:
    """Inside this block each price history is read and adjusted once: one read-only page asks
    for the same few many times."""
    token = _HISTORIES.set({})
    try:
        yield
    finally:
        _HISTORIES.reset(token)


def adjusted(store: KernelStore, ticker: str, on: str) -> list[tuple[str, float]]:
    """Dividend-adjusted closes on or before ``on``, oldest first (see ``one_history``)."""
    held = _HISTORIES.get()
    if held is None:
        return _adjusted(store, ticker, on)
    if (ticker, on) not in held:
        held[ticker, on] = _adjusted(store, ticker, on)
    return list(held[ticker, on])


def _adjusted(store: KernelStore, ticker: str, on: str) -> list[tuple[str, float]]:
    """Each close times (1 - D / previous close) for every later ex-dividend day, the
    publisher's rule. A row with no dividend field is an intraday or non-trading-day quote: it
    is kept only when it is the latest row and no close with dividends follows it, or when no
    close carries dividends."""
    rows = [
        r
        for r in store.series(f"price:{ticker}", end=on)
        if r["value"] is not None and float(r["value"]) > 0
    ]
    last_filled = max((i for i, r in enumerate(rows) if r["dividend"] is not None), default=-1)
    points = [
        (str(r["observed_on"]), float(r["value"]), float(r["dividend"] or 0.0))
        for i, r in enumerate(rows)
        if last_filled < 0 or r["dividend"] is not None or i == len(rows) - 1 > last_filled
    ]
    out: list[tuple[str, float]] = []
    factor = 1.0
    for i in range(len(points) - 1, -1, -1):
        day, close, dividend = points[i]
        out.append((day, close * factor))
        if dividend > 0 and i > 0 and dividend < points[i - 1][1]:
            factor *= 1.0 - dividend / points[i - 1][1]
    return out[::-1]


def _changed(store: KernelStore, row: dict[str, Any]) -> bool:
    day = str(row["observed_on"])
    stored = store.series(str(row["series_key"]), start=day, end=day, latest_only=True)
    return (
        not stored
        or stored[0]["value"] != row["value"]
        or (row.get("dividend") is not None and stored[0]["dividend"] != row["dividend"])
    )


def fx_rate(source: Source, currency: str) -> float | None:
    """USD per one unit of ``currency`` from the publisher's ``<CCY>USD=X`` quote."""
    try:
        return _number(source.quote(f"{currency}USD=X").get("price"))
    except Exception:  # an unofficial API
        return None


def to_currency(
    store: KernelStore, value: float, source: str, target: str, day: str
) -> tuple[float, int | None] | None:
    """``value`` converted from ``source`` to ``target`` currency at the latest rate on or
    before ``day``, with the rate's series id (``None`` when no conversion was needed)."""
    if source == target:
        return value, None
    rates: dict[str, tuple[float, int]] = {}
    for code in {source, target} - {"USD"}:
        found = store.series(f"fx:{code}USD", end=day, latest_only=True)
        if not found or found[0]["value"] is None:
            return None
        rates[code] = (float(found[0]["value"]), int(found[0]["id"]))
    usd = value * rates[source][0] if source != "USD" else value
    converted = usd / rates[target][0] if target != "USD" else usd
    used = rates.get(source) or rates.get(target)
    return converted, used[1] if used else None
