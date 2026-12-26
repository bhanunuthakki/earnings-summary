"""``risk.*``: the Positioning & Risk page (legacy ``allocation.positioning_report``).

Every reading is a ratio or a percent of the book; this module never stores, logs or prints a
market value, cost or quantity. The tax funding ladder reads live tracker positions and
transactions in memory and returns tax per $1,000 raised, never an amount held.

Sections, each with its legacy owner:
- margin of safety (``index_valuation``): passive sleeve earnings yield less the 10-year
  (nominal and real), cash yield, and the active book's weighted DCF expected upside;
- crisis replays and down-day correlation (``crisis_lab``);
- macro shocks (``macro_store`` weekly OLS, ``macro_scenarios``);
- risk share (``book_risk``: Ledoit-Wolf shrunk covariance, Euler contributions);
- ETF look-through and revenue geography (``exposure``), when the data is stored;
- the tax funding ladder (``advisor.tax_ladder``, ``advisor.position_tax``);
- the rotation queue and what-if at a weight (``what_if``, ``candidate_fit``);
- the tactical regime (``tactical_regime``): macro strip, VIX curve, credit regime, trend
  reads and factor and sector leadership;
- failure-mode clusters and the forward stress matrix (``crisis_lab``), merged with the macro
  shocks into the hybrid stress table with stabilizer offsets (``positioning_report``);
- equity duration and holding multiples (``index_valuation``), the holding triage with the
  catalyst queue, and the PM triage queue (``positioning_report``);
- revenue geography and currency (``exposure``) from the issuer's own XBRL (``geography``).

``sync`` adds what the page needs and the kernel lacks: closes, dividends and adjusted
closes back to 2018 for the crisis windows (``price:<T>``), macro series (``macro:<id>``,
publisher FRED or Yahoo), ETF P/E and yield (``etf_pe:<T>``), each followed name's multiples,
sector and next earnings date (``multiples:<T>``) and revenue-geography facts.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import itertools
import json
import math
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast

import numpy as np
import numpy.typing as npt

from kernel import (
    dcf,
    etf,
    factors,
    geography,
    issuers,
    market,
    portfolio,
    prebrief,
    roster,
    style,
    thesis,
    valuation,
)
from kernel.store import KernelStore

Arr = npt.NDArray[np.float64]
TRADING_DAYS = 252
HISTORY_START, HISTORY_NEED = "2018-01-02", "2018-09-10"
CASH = frozenset({"SGOV", "FDRXX", "BIL", "SHV", "USD", "CASH", "CURRENCY", "CUR:USD"})
UNPRICED = frozenset({"FDRXX", "USD", "CASH", "CURRENCY", "CUR:USD"})  # no daily close
BENCHMARKS = (
    ("SPY", "S&P 500 (cap weight)"),
    ("QQQ", "Nasdaq 100 (growth)"),
    ("RSP", "S&P 500 equal weight"),
    ("IWM", "Russell 2000 (small cap)"),
    ("AVDV", "Intl small-cap value"),
    ("VWO", "Emerging markets"),
    ("VTI", "US total market"),
    ("VOO", "S&P 500 (VOO)"),
    ("FLKR", "South Korea"),
    ("SGOV", "0-3M Treasury bills (cash)"),
)
ETFS = frozenset(
    {t for t, _ in BENCHMARKS}
    | {"AVDE", "AVUV", "VDE", "VTV", "VUG", "MTUM", "QUAL", "USMV", "TLT", "HYG", "QNDX"}
    | {"XLP", "XLU", "XLK", "XLV", "XLE", "XLF"}
)
CRISES = (
    ("gfc_2008", "2008-09 GFC", "2007-10-09", "2009-03-09"),
    ("china_2015", "2015-16 China/Industrial", "2015-05-21", "2016-02-11"),
    ("q4_2018", "Q4 2018 tightening", "2018-09-20", "2018-12-24"),
    ("covid_2020", "Q1 2020 COVID", "2020-02-19", "2020-03-23"),
    ("bull_2021", "2021 exuberant bull", "2021-01-04", "2021-12-31"),
    ("bear_2022", "2022 rate bear", "2022-01-03", "2022-10-12"),
    ("yen_2024", "Aug 2024 semi/carry pullback", "2024-07-16", "2024-08-05"),
    ("tariff_2025", "2025 tariff/AI drawdown", "2025-02-19", "2025-04-08"),
)
# M-71: named sector/index proxies for holdings lacking price history in older regimes.
CRISIS_PROXIES: dict[str, tuple[str, ...]] = {
    **dict.fromkeys(
        (
            "AVGO",
            "TSM",
            "NVDA",
            "QCOM",
            "ASML",
            "SNPS",
            "MRVL",
            "AMD",
            "KLAC",
            "AMAT",
            "MU",
            "MPWR",
        ),
        ("SMH", "QQQ", "SPY"),
    ),
    **dict.fromkeys(
        ("NOW", "VEEV", "RBRK", "PCOR", "WIX", "DDOG", "SNOW", "CRWD", "KVYO", "ORCL"),
        ("IGV", "QQQ", "SPY"),
    ),
    **dict.fromkeys(("MELI", "NU", "DLO", "VWO", "SE"), ("EEM", "QQQ", "SPY")),
    **dict.fromkeys(("AMZN", "GOOGL", "META", "UBER", "BKNG", "RDDT", "MSFT"), ("QQQ", "SPY")),
    **dict.fromkeys(("BIRK", "ONON", "LVMUY", "TJX", "VFC", "NTDOY"), ("SPY",)),
    **dict.fromkeys(("SOFI", "COIN", "BN", "JPM", "HDB"), ("XLF", "SPY")),
    **dict.fromkeys(("LLY", "NVO", "TMO", "TWST"), ("XLV", "SPY")),
}
# M-72: explicit currency basket mapping for passive index ETFs.
PASSIVE_CURRENCY_BASKETS: dict[str, str] = {
    "VTI": "USD",
    "VOO": "USD",
    "SPY": "USD",
    "QQQ": "USD",
    "RSP": "USD",
    "IWM": "USD",
    "AVUV": "USD",
    "VTV": "USD",
    "VUG": "USD",
    "SGOV": "USD",
    "BIL": "USD",
    "SHV": "USD",
    "TLT": "USD",
    "HYG": "USD",
    "AVDV": "DEV_EX_US_BASKET",
    "AVDE": "DEV_EX_US_BASKET",
    "EFA": "DEV_EX_US_BASKET",
    "VWO": "EM_BASKET",
    "EEM": "EM_BASKET",
    "VXUS": "INTL_BASKET",
    "VT": "INTL_BASKET",
    "FLKR": "KRW",
}
# id: (publisher, code, invert); rate series regress on first differences in points.
MACRO = {
    "fed_funds": ("fred", "DFF", False),
    "us_2y": ("fred", "DGS2", False),
    "us_10y": ("fred", "DGS10", False),
    "us_30y": ("fred", "DGS30", False),
    "tips_10y": ("fred", "DFII10", False),
    "hy_oas": ("fred", "BAMLH0A0HYM2", False),
    "vix": ("fred", "VIXCLS", False),
    "usd_brl": ("fred", "DEXBZUS", False),
    "usd_eur": ("fred", "DEXUSEU", True),
    "brent": ("fred", "DCOILBRENTEU", False),
    "dxy": ("yahoo", "DX-Y.NYB", False),
    "copper": ("yahoo", "HG=F", False),
    "gold": ("yahoo", "GC=F", False),
    "sox": ("yahoo", "^SOX", False),
    "vix3m": ("fred", "VXVCLS", False),
}
RATES = frozenset({"fed_funds", "us_2y", "us_10y", "us_30y", "tips_10y", "hy_oas"})
MIN_R2, MIN_N, MACRO_LOOKBACK_DAYS, MIN_WEEKS = 0.05, 30, 252, 12
# (id, title, ((series, signed magnitude, unit), ...)) — legacy src/macro_scenarios.py
SCENARIOS: tuple[tuple[str, str, tuple[tuple[str, float, str], ...]], ...] = (
    ("fed_cuts_50bps", "Fed cuts 50bps in one move",
     (("fed_funds", -50, "bps"), ("us_10y", -25, "bps"), ("usd_eur", -2.5, "pct"),
      ("gold", 4.0, "pct"))),
    ("fed_hikes_25bps", "Fed hikes 25bps unexpectedly",
     (("fed_funds", 25, "bps"), ("us_10y", 15, "bps"), ("usd_eur", 2.0, "pct"),
      ("usd_brl", 3.0, "pct"))),
    ("usd_brl_up_15pct", "BRL devalues 15% vs USD",
     (("usd_brl", 15.0, "pct"), ("usd_eur", 3.0, "pct"))),
    ("oil_to_50", "Brent crashes to ~$50/bbl",
     (("brent", -30.0, "pct"), ("us_10y", -20, "bps"), ("usd_brl", 5.0, "pct"))),
    ("copper_doubles", "Copper doubles on a supply squeeze",
     (("copper", 100.0, "pct"), ("gold", 15.0, "pct"), ("usd_eur", -3.0, "pct"))),
    ("recession_2026", "US recession in 2026",
     (("fed_funds", -100, "bps"), ("us_10y", -60, "bps"), ("brent", -25.0, "pct"),
      ("copper", -30.0, "pct"), ("vix", 50.0, "pct"), ("sox", -25.0, "pct"))),
    ("fiscal_term_premium_steepener", "Fiscal / term-premium bear steepener",
     (("us_10y", 50, "bps"), ("us_30y", 65, "bps"), ("tips_10y", 35, "bps"),
      ("us_2y", 10, "bps"))),
    ("credit_funding_stress", "Credit and funding-chain stress",
     (("hy_oas", 150, "bps"), ("vix", 60.0, "pct"), ("us_10y", -40, "bps"),
      ("us_2y", -60, "bps"), ("dxy", 3.0, "pct"))),
)  # fmt: skip
ANALOGS = {  # legacy src/macro_scenarios.py historical_analog
    "fed_cuts_50bps": "July 2019 mid-cycle cut + March 2020 emergency cut",
    "fed_hikes_25bps": "May 2023 surprise pause-then-skip cycle",
    "usd_brl_up_15pct": "2014-15 commodity collapse / 2020 COVID dislocation",
    "oil_to_50": "2014-15 oil crash / Q1 2020 demand shock",
    "copper_doubles": "2020-21 post-COVID demand snapback + grid-build cycles",
    "recession_2026": "2008 broad credit / 2001 capex unwind",
    "fiscal_term_premium_steepener": "Aug-Oct 2023 Treasury supply / term-premium repricing",
    "credit_funding_stress": "March 2023 regional-bank / 2016 credit spread blowout",
}
# Tactical regime (legacy allocation.tactical_regime): (series, label, delta unit).
STRIP = (
    ("us_2y", "US 2Y", "bps"), ("us_10y", "US 10Y", "bps"), ("us_30y", "US 30Y", "bps"),
    ("tips_10y", "10Y TIPS real", "bps"), ("hy_oas", "HY OAS", "bps"), ("dxy", "DXY", "%"),
    ("brent", "Brent", "%"), ("gold", "Gold", "%"), ("vix", "VIX", "%"), ("vix3m", "VIX3M", "%"),
)  # fmt: skip
SPREADS = (
    ("value_vs_growth", "Value vs growth (VTV - VUG)", "VTV", "VUG"),
    ("equal_vs_cap", "Equal vs cap weight (RSP - SPY)", "RSP", "SPY"),
    ("low_vol_vs_mkt", "Low vol vs market (USMV - SPY)", "USMV", "SPY"),
    ("quality_vs_mkt", "Quality vs market (QUAL - SPY)", "QUAL", "SPY"),
    ("momentum_vs_mkt", "Momentum vs market (MTUM - SPY)", "MTUM", "SPY"),
    ("small_vs_large", "Small vs large (IWM - SPY)", "IWM", "SPY"),
    ("long_treasury", "Long Treasuries (TLT)", "TLT", None),
    ("high_yield_etf", "High yield credit (HYG)", "HYG", None),
    ("t_bills", "0-3M T-bills (SGOV)", "SGOV", None),
    ("staples_rs", "Staples (XLP - SPY)", "XLP", "SPY"),
    ("utilities_rs", "Utilities (XLU - SPY)", "XLU", "SPY"),
    ("healthcare_rs", "Health care (XLV - SPY)", "XLV", "SPY"),
    ("financials_rs", "Financials (XLF - SPY)", "XLF", "SPY"),
    ("energy_rs", "Energy (XLE - SPY)", "XLE", "SPY"),
    ("tech_rs", "Technology (XLK - SPY)", "XLK", "SPY"),
)
REGIME_PROXIES = frozenset(t for _, _, a, b in SPREADS for t in (a, b) if t)
# Failure-mode clusters (legacy crisis_lab): a business factor or a ticker -> (cluster, driver).
LATAM, CLOUD, REAL = (
    "LatAm Digital & Credit",
    "High-Multiple Cloud / SW",
    "Real Assets, Travel & Energy",
)
PHARMA, AI, ADS = (
    "Healthcare / Pharma Single",
    "AI / Foundry & Data Infra",
    "Digital Ads & Platforms",
)
US_BETA, US_VALUE, EX_US = (
    "US Broad & Cap-Weight Beta",
    "US Equal-Wt & Cyclical Value",
    "EM & Ex-US Value / Cyclicals",
)
FACTOR_CLUSTER = {
    "Brazil consumer credit": (LATAM, "Brazil/LatAm credit cycle, Selic rates & local FX"),
    "LatAm consumer/FX": (LATAM, "LatAm e-commerce/payments demand, local rates & FX"),
    "Mexico expansion": (LATAM, "Mexico consumer lending & logistics expansion"),
    "US enterprise IT budgets": (CLOUD, "Enterprise IT spend, seat growth & duration compression"),
    "cybersecurity/data-resilience": (
        CLOUD,
        "Enterprise cyber/SaaS multiples, SBC & rate sensitivity",
    ),
    "life sciences cloud software": (CLOUD, "Pharma R&D IT budgets & SaaS multiple sensitivity"),
    "alternative-asset fundraising": (REAL, "CRE/infra carry, fundraising & long-end rates"),
    "global travel demand": (REAL, "Global leisure/mobility demand & take rates"),
    "rides/delivery marketplace": (REAL, "Urban mobility, take rates & AV competition"),
    "GLP-1/obesity reimbursement": (PHARMA, "GLP-1 volume/pricing, payer access & pipeline"),
    "insulin/diabetes pricing": (PHARMA, "Diabetes care pricing & reimbursement policy"),
    "AI capex/data-volume": (AI, "Global AI capex cycle & data-infrastructure demand"),
    "digital ad spend": (ADS, "Digital ad budgets & platform engagement"),
    "SMB web/e-commerce": (ADS, "SMB formation & commerce tooling spend"),
    "rates/duration": (CLOUD, "Discount-rate duration sensitivity"),
}
TICKER_CLUSTER = {
    "VTI": (US_BETA, "US nominal growth & cap-weighted beta"),
    "SPY": (US_BETA, "US S&P 500 mega-cap concentration & ERP"),
    "VOO": (US_BETA, "US S&P 500 mega-cap concentration & ERP"),
    "QQQ": (US_BETA, "US mega-cap tech/growth multiple beta"),
    "RSP": (US_VALUE, "US equal-weight industrial & mid-cap breadth"),
    "AVUV": (US_VALUE, "US small-cap value & refinancing credit spreads"),
    "IWM": (US_VALUE, "US small-cap cyclical & credit sensitivity"),
    "AVDV": (EX_US, "Int'l developed small-cap value & EUR/JPY/GBP FX"),
    "AVDE": (EX_US, "Int'l developed large-cap value & ex-US rates"),
    "FLKR": (EX_US, "Korea semis/autos/chaebol export cycle & KRW"),
    "VWO": (EX_US, "Broad emerging-market growth & USD cycle"),
    "VDE": (REAL, "Crude/natgas curve & upstream energy capex"),
    "XLE": (REAL, "Energy commodities & refining margins"),
    "MELI": (LATAM, "LatAm e-commerce/payments & fintech credit"),
    "NU": (LATAM, "Brazil/MX consumer credit, Selic & BRL FX"),
    "BN": (REAL, "CRE/infra asset carry, fundraising & long yields"),
    "BKNG": (REAL, "Global leisure travel & consumer discretionary"),
    "UBER": (REAL, "Mobility/delivery demand & AV disintermediation"),
    "RBRK": (CLOUD, "Enterprise cyber/SaaS multiples, SBC & rate sensitivity"),
    "NOW": (CLOUD, "Enterprise IT spend & SaaS multiple compression"),
    "VEEV": (CLOUD, "Life-sciences IT spend & multiple sensitivity"),
    "NVO": (PHARMA, "GLP-1 volume/pricing & payer reimbursement"),
    "TSM": (AI, "Global AI capex cycle & Taiwan Strait geopolitics"),
}
TRIM_PCT, BLIND_SPOT_PCT = 12.0, -8.0
# Candidate fit (legacy candidate_fit): best-first (threshold, multiplier) bands.
SHARPE_BANDS, SHARPE_FLOOR = ((0.30, 1.25), (0.10, 1.12), (-0.10, 1.0), (-0.30, 0.90)), 0.80
DIVERS_BANDS, DIVERS_FLOOR = ((0.2, 1.20), (0.4, 1.10), (0.6, 1.0), (0.8, 0.92)), 0.85
FIT_WEIGHT, CORR_TREND_OBS, CORR_TREND_DELTA = 0.03, 63, 0.10
TAX_DEFAULT = {
    "federal_ordinary_rate": 0.32,
    "federal_lt_rate": 0.15,
    "niit_rate": 0.038,
    "state_rate": 0.093,
}
SHELTERED = frozenset({"pretax", "roth", "hsa", "tax_free", "tax_deferred"})
TRIM_FRACTION, TRIM_THRESHOLD_PCT, WAIT_DAYS, WASH_DAYS, QTY_TOL = 0.20, 12.0, 60, 30, 0.01
WHAT_IF_PRESETS = (1, 2, 3, 5, 8, 10, 12, 15, 20, 25)
# The publisher's ratios of a quote to the issuer's statements, and those the kernel converts.
STATEMENT_RATIOS = ("forward_pe", "trailing_pe", "peg", "price_to_sales", "ev_to_fcf", "yield_pct")
KERNEL_RATIOS, KERNEL_RATIO_DAYS = ("forward_pe", "trailing_pe", "price_to_sales"), 30
OFFSET_SECTOR = "Unclassified"  # the tracker's bucket for the short option and margin offset


def _stamp() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="microseconds")


def _row(
    key: str,
    ticker: str,
    kind: str,
    day: str,
    value: float | None,
    unit: str,
    publisher: str,
    detail: Mapping[str, Any] | None = None,
    currency: str | None = None,
) -> dict[str, Any]:
    return {
        "series_key": key,
        "ticker": ticker,
        "kind": kind,
        "observed_on": day,
        "period_end": None,
        "value": value,
        "unit": unit,
        "currency": currency,
        "publisher": publisher,
        "detail_json": json.dumps(dict(detail), sort_keys=True) if detail else None,
        "captured_at": _stamp(),
        "supersedes_id": None,
        "dividend": None,  # schema v6 price columns: no non-price row carries them
        "adj_close": None,
    }


# --- sync: long closes, macro series, ETF valuations ------------------------------------------


def _fred(code: str, start: str) -> list[tuple[str, float]]:
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={code}&cosd={start}"
    request = urllib.request.Request(url, headers={"User-Agent": "kernel-risk/1"})
    with urllib.request.urlopen(request, timeout=20) as response:
        text = response.read().decode("utf-8")
    out: list[tuple[str, float]] = []
    for line in list(csv.reader(io.StringIO(text)))[1:]:
        if len(line) == 2 and line[1] not in ("", "."):
            out.append((line[0][:10], float(line[1])))
    return out


def _etf_info(ticker: str) -> dict[str, Any]:
    import yfinance

    return cast(dict[str, Any], yfinance.Ticker(ticker).info or {})


def sync(
    store: KernelStore,
    source: market.Source,
    *,
    today: dt.date,
    fred: Callable[[str, str], list[tuple[str, float]]] = _fred,
    info: Callable[[str], dict[str, Any]] = _etf_info,
    sec: Callable[[str], bytes] | None = None,
) -> dict[str, Any]:
    """Add closes back to 2018 for the book, benchmarks and regime proxies, macro series, ETF
    P/E, each followed name's multiples and the revenue-geography facts. A failed name or
    series is reported and skipped; stored days are never stored again."""
    weights = portfolio.book(store, today.isoformat())["weights"]
    listed = {str(r["ticker"]) for name in roster.LISTS for r in store.owner_list(name)}
    proxies = {*style.PROXIES, *REGIME_PROXIES, *(t for t, _ in BENCHMARKS)}
    names = sorted({*weights, *listed, *proxies} - UNPRICED)
    failed: list[str] = []
    added = 0
    for t in names:
        last = store.series(f"price:{t}", latest_only=True)
        currency = str(last[0]["currency"]) if last and last[0]["currency"] else None
        try:
            bars = market.fetch_bars(store, t, source, HISTORY_START, HISTORY_NEED)
        except Exception as error:  # an unofficial API: the failure is this name's alone
            failed.append(f"price:{t}:{type(error).__name__}")
            continue
        rows = market.bar_rows(store, t, bars, currency=currency, captured=_stamp())
        added += len(store.add_series([r for r in rows if r["value"] > 0]))
    start = (today - dt.timedelta(days=3 * 366)).isoformat()
    for sid, (publisher, code, invert) in MACRO.items():
        last = store.series(f"macro:{sid}", latest_only=True)
        since = max(start, str(last[0]["observed_on"]) if last else "")
        try:
            points = fred(code, since) if publisher == "fred" else source.history(code, since)
        except Exception as error:  # a public feed: the failure is this series' alone
            failed.append(f"macro:{sid}:{type(error).__name__}")
            continue
        unit = "pct" if sid in RATES else "level"
        rows = [
            _row(
                f"macro:{sid}",
                "MACRO",
                "price",
                d,
                1 / v if invert else v,
                unit,
                "fred" if publisher == "fred" else market.PUBLISHER,
                {"code": code},
            )
            for d, v in points
            if d > since and math.isfinite(v) and (v > 0 or sid in RATES)
        ]
        added += len(store.add_series(rows))
    held_etfs = {t for t, r in weights.items() if is_etf(t, r)}
    for t in sorted(held_etfs | {t for t, _ in BENCHMARKS}):
        try:
            got = info(t)
        except Exception as error:  # an unofficial API
            failed.append(f"etf_pe:{t}:{type(error).__name__}")
            continue
        forward, trailing = _positive(got.get("forwardPE")), _positive(got.get("trailingPE"))
        raw_yield = _positive(got.get("yield")) or _positive(got.get("trailingAnnualDividendYield"))
        yield_pct = (raw_yield * 100 if raw_yield <= 0.25 else raw_yield) if raw_yield else None
        detail = {
            "forward_pe": forward,
            "trailing_pe": trailing,
            "yield_pct": yield_pct,
            "basis": "forward_pe" if forward else "trailing_pe" if trailing else None,
        }
        last = store.series(f"etf_pe:{t}", end=today.isoformat(), latest_only=True)
        if last and last[0]["detail_json"] == json.dumps(detail, sort_keys=True):
            continue
        row = _row(
            f"etf_pe:{t}",
            t,
            "valuation",
            today.isoformat(),
            forward or trailing,
            "multiple",
            market.PUBLISHER,
            detail,
        )
        added += len(store.add_series([row]))
    followed = sorted({*weights, *listed} - set(proxies) - CASH - held_etfs)
    for t in followed:
        try:
            got = info(t)
        except Exception as error:  # an unofficial API
            failed.append(f"multiples:{t}:{type(error).__name__}")
            continue
        detail = multiples_detail(got, t)
        if detail.get("reporting_currency"):  # the kernel's converted multiples, for ``_ratios``
            try:
                valuation.forward(store, t, today)
                valuation.trailing_pe(store, t, today)
                valuation.price_to_sales(store, t, today)
            except Exception as error:  # this name's alone: its publisher row is still stored
                failed.append(f"valuation:{t}:{type(error).__name__}")
        last = store.series(f"multiples:{t}", end=today.isoformat(), latest_only=True)
        # ``issuers.json`` states a currency even for an empty payload: that is no reading.
        if not any(v is not None for k, v in detail.items() if k != "reporting_currency") or (
            last and last[0]["detail_json"] == json.dumps(detail, sort_keys=True)
        ):
            continue
        value = detail["forward_pe"] or detail["trailing_pe"]
        row = _row(f"multiples:{t}", t, "valuation", today.isoformat(), value, "multiple",
                   market.PUBLISHER, detail)  # fmt: skip
        added += len(store.add_series([row]))
    active = [t for t in followed if store.issuer_id(t) is not None]
    geo = geography.sync(store, active, **({"get": sec} if sec else {}))
    failed += [f"geography:{f}" for f in geo["failed"]]
    return {
        "status": "ok" if not failed else "partial",
        "rows": added,
        "facts": geo["facts"],
        "failed": failed,
    }


def reporting_currency(ticker: str, quote: str, published: object = None) -> str | None:
    """The currency of the issuer's statements when it is not the quote's, else ``None``:
    ``issuers.json`` first, then the publisher's own statement currency."""
    known = (issuers.profile(ticker).get("currency"), published)
    return next((str(c) for c in known if c and c != quote), None)


def _no_ratios(currency: str) -> dict[str, Any]:
    return dict.fromkeys((*STATEMENT_RATIOS, "peg_basis")) | {"reporting_currency": currency}


def multiples_detail(got: Mapping[str, Any], ticker: str = "") -> dict[str, Any]:
    """The publisher fields legacy ``index_valuation`` kept per name, bounded as it bounded
    them, plus the sector and the next earnings date (legacy ``earnings_calendar``). The
    publisher divides a quote by statements in another currency without converting, so such a
    name keeps none of its ``STATEMENT_RATIOS`` and states its ``reporting_currency``."""

    def bounded(key: str, lo: float, hi: float) -> float | None:
        v = _positive(got.get(key)) if lo > 0 else _num(got.get(key))
        return v if v is not None and lo <= v <= hi else None

    peg = bounded("pegRatio", 0.05, 20.0)
    trailing_peg = bounded("trailingPegRatio", 0.05, 20.0) if peg is None else None
    ev, fcf = _positive(got.get("enterpriseValue")), _positive(got.get("freeCashflow"))
    growth = bounded("revenueGrowth", -1.0, 5.0)
    raw_yield = _positive(got.get("yield")) or _positive(got.get("trailingAnnualDividendYield"))
    stamp = _num(got.get("earningsTimestampStart")) or _num(got.get("earningsTimestamp"))
    sector = got.get("sector")
    foreign = reporting_currency(
        ticker, str(got.get("currency") or "USD"), got.get("financialCurrency")
    )
    return {
        "forward_pe": _positive(got.get("forwardPE")),
        "trailing_pe": _positive(got.get("trailingPE")),
        "peg": peg or trailing_peg,
        "peg_basis": "peg_ratio" if peg else "trailing_peg" if trailing_peg else None,
        "price_to_sales": bounded("priceToSalesTrailing12Months", 0.05, 200.0),
        "ev_to_fcf": round(ev / fcf, 1) if ev and fcf and 0.5 <= ev / fcf <= 300 else None,
        "revenue_growth_pct": round(growth * 100, 1) if growth is not None else None,
        "yield_pct": (raw_yield * 100 if raw_yield <= 0.25 else raw_yield) if raw_yield else None,
        "sector": sector.strip() if isinstance(sector, str) and sector.strip() else None,
        "next_earnings": dt.datetime.fromtimestamp(stamp, dt.UTC).date().isoformat()
        if stamp
        else None,
        "earnings_confirmed": got.get("isEarningsDateEstimate") is False if stamp else None,
    } | (_no_ratios(foreign) if foreign else {})


def _positive(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value > 0 else None


def is_etf(ticker: str, row: Mapping[str, Any] | None = None) -> bool:
    detail = json.loads(row["detail_json"] or "{}") if row is not None else None
    return ticker in ETFS or (
        isinstance(detail, dict) and bool(cast(dict[str, Any], detail).get("fund"))
    )


def sleeves(store: KernelStore, weights: Mapping[str, Any]) -> dict[str, str]:
    """Each held name as cash, passive (an ETF or fund), active (a kernel issuer) or
    unclassified."""
    return {
        t: "cash"
        if t in CASH
        else "passive"
        if is_etf(t, r)
        else "active"
        if store.issuer_id(t) is not None
        else "unclassified"
        for t, r in weights.items()
    }


# --- returns ---------------------------------------------------------------------------------


def closes(store: KernelStore, ticker: str, on: str) -> list[tuple[str, float]]:
    """Dividend-adjusted closes: every return, volatility, beta and replay on this page uses
    them, as legacy did (FMP ``adjClose``). Prices for multiples and DCF stay plain."""
    return market.adjusted(store, ticker, on)


def log_returns(points: Sequence[tuple[str, float]]) -> dict[str, float]:
    return {d: math.log(c / p) for (_, p), (d, c) in itertools.pairwise(points)}


def aligned(
    returns: Mapping[str, Mapping[str, float]], *, lookback: int = 252, min_overlap: int = 120
) -> tuple[list[str], list[str], Arr, dict[str, str]] | None:
    """Tickers, dates and the day-by-ticker matrix on the common calendar. A name with too
    little history is dropped first, then the shortest until the overlap clears the bar."""
    dropped = {
        t: f"only {len(r)} daily returns on file (need {min_overlap})"
        for t, r in returns.items()
        if len(r) < min_overlap
    }
    kept = {t: r for t, r in returns.items() if t not in dropped}
    while len(kept) >= 2:
        calendars = [set(r) for r in kept.values()]
        common: set[str] = calendars[0].intersection(*calendars[1:])
        if len(common) >= min_overlap:
            dates, tickers = sorted(common)[-lookback:], sorted(kept)
            matrix = np.array([[kept[t][d] for t in tickers] for d in dates], dtype=np.float64)
            return tickers, dates, matrix, dropped
        shortest = min(kept, key=lambda t: (len(kept[t]), t))
        dropped[shortest] = f"calendar overlap with the rest of the book below {min_overlap} days"
        del kept[shortest]
    return None


def ledoit_wolf(x: Arr) -> tuple[Arr, float]:
    """Σ* = δ·μI + (1−δ)·S with the Ledoit-Wolf (2004) intensity δ."""
    t_obs, n = x.shape
    xc = x - x.mean(axis=0)
    s = (xc.T @ xc) / t_obs
    target = float(np.trace(s)) / n * np.eye(n)
    d2 = float(((s - target) ** 2).sum())
    if d2 <= 0.0:
        return s, 0.0
    b2 = sum(float(((np.outer(row, row) - s) ** 2).sum()) for row in xc) / t_obs**2
    delta = min(1.0, b2 / d2)
    return delta * target + (1.0 - delta) * s, delta


def _stats(series: Arr, risk_free: float | None) -> tuple[float, float | None]:
    """Annualized volatility and Sharpe of a daily log-return series (population moments)."""
    sd = float(series.std())
    vol = sd * math.sqrt(TRADING_DAYS)
    if sd <= 0 or risk_free is None:
        return vol, None
    return vol, (float(series.mean()) * TRADING_DAYS - risk_free) / vol


def _beta(asset: Sequence[float], bench: Sequence[float]) -> float | None:
    a, b = np.asarray(asset), np.asarray(bench)
    var = float(b.var())
    return float(((a - a.mean()) * (b - b.mean())).mean()) / var if var > 0 else None


def growth_tilt(store: KernelStore, ticker: str, on: str, min_overlap: int = 120) -> float | None:
    """The beta to QQQ less the beta to SPY on daily log returns."""
    mine = log_returns(closes(store, ticker, on))
    betas: list[float] = []
    for bench in ("QQQ", "SPY"):
        other = log_returns(closes(store, bench, on))
        days = sorted(set(mine) & set(other))
        got = (
            _beta([mine[d] for d in days], [other[d] for d in days])
            if len(days) >= min_overlap
            else None
        )
        if got is None:
            return None
        betas.append(got)
    return betas[0] - betas[1]


# --- sections --------------------------------------------------------------------------------


def risk_share(store: KernelStore, weights: Mapping[str, float], on: str) -> dict[str, Any]:
    """Each risky name's share of book volatility from a shrunk one-year covariance. Its weight
    is its share of the whole long book, cash included, as on every other card."""
    weights = portfolio.normalized_weights(weights)
    risky = {t: w for t, w in weights.items() if t not in CASH and w > 0}
    got = aligned({t: log_returns(closes(store, t, on)) for t in sorted(risky)})
    if got is None:
        return {"available": False, "reason": "fewer than two holdings share 120 trading days"}
    tickers, dates, matrix, dropped = got
    sigma, delta = ledoit_wolf(matrix)
    w = np.array([risky[t] for t in tickers])
    w = w / w.sum()
    var = float(w @ sigma @ w)
    if var <= 0:
        return {"available": False, "reason": "degenerate covariance"}
    vol = math.sqrt(var)
    marginal = sigma @ w / vol
    asset_vol = np.sqrt(np.clip(np.diag(sigma), 0, None))
    rows: list[dict[str, Any]] = [
        {
            "ticker": t,
            "weight_pct": risky[t] * 100,
            "risk_share_pct": float(w[i] * marginal[i] / vol) * 100,
            "marginal_vol_pct": float(marginal[i]) * math.sqrt(TRADING_DAYS) * 100,
            "corr_to_book": float((sigma @ w)[i] / (asset_vol[i] * vol)) if asset_vol[i] else 0.0,
        }
        for i, t in enumerate(tickers)
    ]
    return {
        "available": True,
        "book_vol_pct": vol * math.sqrt(TRADING_DAYS) * 100,
        "shrinkage": delta,
        "observations": len(dates),
        "prices_through": dates[-1],
        "rows": sorted(rows, key=lambda r: -r["risk_share_pct"]),
        "dropped": dropped,
    }


def _max_drawdown_pct(returns_pct: Sequence[float]) -> float:
    """Peak-to-trough maximum drawdown (<= 0, in percent) along a cumulative return series."""
    peak = 1.0
    worst = 0.0
    for r in returns_pct:
        level = 1.0 + r / 100.0
        if level > peak:
            peak = level
        if peak > 0:
            dd = (level / peak - 1.0) * 100.0
            if dd < worst:
                worst = dd
    return round(worst, 1)


def crisis_replays(
    store: KernelStore, weights: Mapping[str, float], on: str
) -> list[dict[str, Any]]:
    """Today's book through multi-cycle historical regimes against SPY and QQQ.
    Computes both peak-to-trough max drawdown (``trough_pct``) and window return
    (``book_pct`` / ``window_pct``). Holdings lacking price history in older windows use a
    named sector/index proxy from ``CRISIS_PROXIES`` when available, with explicit
    ``direct_weight_pct`` vs ``proxy_weight_pct`` disclosure. Unmapped names stay in
    ``missing``. Cash is flat when it has no closes. Under 30% covered weight, no result."""
    pct = {t: w * 100 for t, w in portfolio.normalized_weights(weights).items()}
    proxy_tickers = {p for t in pct for p in CRISIS_PROXIES.get(t, ())}
    history = {t: closes(store, t, on) for t in sorted({*pct, "SPY", "QQQ", *proxy_tickers})}
    out: list[dict[str, Any]] = []
    for cid, label, start, end in CRISES:
        late = (dt.date.fromisoformat(start) + dt.timedelta(days=10)).isoformat()

        def window(
            t: str, start: str = start, end: str = end, late: str = late
        ) -> list[tuple[str, float]]:
            got = [(d, c) for d, c in history.get(t, []) if start <= d <= end]
            return got if len(got) >= 2 and got[0][0] <= late else []

        spy, qqq = window("SPY"), window("QQQ")
        head: dict[str, Any] = {"id": cid, "label": label, "start": start, "end": end}
        if not spy:
            out.append(head | {"available": False, "reason": "no SPY closes for the window"})
            continue
        spy_dd = round((spy[-1][1] / spy[0][1] - 1) * 100, 1)
        qqq_dd = round((qqq[-1][1] / qqq[0][1] - 1) * 100, 1) if qqq else None
        covered, direct_w, proxy_w, pain = 0.0, 0.0, 0.0, 0.0
        missing: list[str] = []
        proxied: dict[str, str] = {}
        legs: list[dict[str, Any]] = []
        paths: dict[str, list[tuple[str, float]]] = {}
        flat_cash = 0.0
        for t, w in sorted(pct.items(), key=lambda kv: (-kv[1], kv[0])):
            win = window(t)
            used_proxy: str | None = None
            if t in CASH and not win:
                ret, flat_cash = 0.0, flat_cash + w
                direct_w += w
            elif win:
                ret, paths[t] = round((win[-1][1] / win[0][1] - 1) * 100, 1), win
                direct_w += w
            else:
                proxy_win: list[tuple[str, float]] = []
                for p_sym in CRISIS_PROXIES.get(t, ()):
                    if cand := window(p_sym):
                        used_proxy, proxy_win = p_sym, cand
                        break
                if used_proxy is not None and proxy_win:
                    ret = round((proxy_win[-1][1] / proxy_win[0][1] - 1) * 100, 1)
                    paths[t] = proxy_win
                    proxied[t] = used_proxy
                    proxy_w += w
                else:
                    missing.append(t)
                    continue
            covered += w
            pain += round(w / 100 * ret, 2)
            leg: dict[str, Any] = {
                "ticker": t,
                "weight_pct": w,
                "return_pct": ret,
                "nav_pct": round(w / 100 * ret, 2),
            }
            if used_proxy is not None:
                leg["proxy"] = used_proxy
            legs.append(leg)
        head |= {
            "coverage_pct": round(covered, 1),
            "direct_weight_pct": round(direct_w, 1),
            "proxy_weight_pct": round(proxy_w, 1),
            "proxied": proxied,
            "missing": missing,
            "spy_pct": spy_dd,
            "qqq_pct": qqq_dd,
        }
        if covered < 30.0 or not paths:
            out.append(
                head | {"available": False, "reason": f"covered weight {covered:.1f}% below 30%"}
            )
            continue
        book_dd = round(pain / (covered / 100), 1)
        denom = sum(pct[t] for t in paths) + flat_cash
        base = {t: _on_or_before(p, spy[0][0]) for t, p in paths.items()}
        path = [
            (
                d,
                round(
                    sum(
                        pct[t] * (_on_or_before(p, d) / base[t] - 1) * 100 for t, p in paths.items()
                    )
                    / denom,
                    2,
                ),
                round((c / spy[0][1] - 1) * 100, 2),
            )
            for d, c in spy
        ]
        trough = _max_drawdown_pct([b for _, b, _ in path])
        spy_trough = _max_drawdown_pct([s for _, _, s in path])
        out.append(
            head
            | {
                "available": True,
                "book_pct": book_dd,
                "window_pct": book_dd,
                "trough_pct": trough,
                "spy_trough_pct": spy_trough,
                "spread_bps": round((book_dd - spy_dd) * 100),
                "worst": sorted(legs, key=lambda leg: leg["nav_pct"])[:5],
                "legs": sorted(legs, key=lambda leg: leg["nav_pct"]),
                "path": path,
            }
        )
    return out


def _on_or_before(points: Sequence[tuple[str, float]], day: str) -> float:
    price = points[0][1]
    for d, c in points:
        if d > day:
            break
        price = c
    return price


def down_days(store: KernelStore, weights: Mapping[str, float], on: str) -> dict[str, Any]:
    """Correlations among the ten largest risky names and SPY on SPY's worst 10% of days."""
    top = [
        t
        for t, _ in sorted(
            ((t, w) for t, w in weights.items() if t not in CASH and w > 0),
            key=lambda kv: (-kv[1], kv[0]),
        )[:10]
    ]
    names = [*top, "SPY"] if "SPY" not in top else top
    got = aligned({t: log_returns(closes(store, t, on)) for t in names}, lookback=504)
    if got is None or "SPY" not in got[0]:
        return {"available": False, "reason": "need SPY and a held name with 120 shared days"}
    tickers, _, matrix, _ = got
    spy = matrix[:, tickers.index("SPY")]
    cut = float(np.quantile(spy, 0.10))
    stress = matrix[spy <= cut, :]
    if stress.shape[0] < 15:
        return {"available": False, "reason": f"only {stress.shape[0]} worst-decile SPY days"}
    order = sorted(
        range(len(tickers)),
        key=lambda i: (tickers[i] == "SPY", -weights.get(tickers[i], 0.0), tickers[i]),
    )
    order = [i for i in order if float(stress[:, i].std()) > 1e-10]
    corr = np.clip(np.corrcoef(stress[:, order], rowvar=False), -1, 1)
    return {
        "available": True,
        "stress_days": int(stress.shape[0]),
        "spy_cutoff_pct": round((math.exp(cut) - 1) * 100, 2),
        "tickers": [tickers[i] for i in order],
        "matrix": [[round(float(v), 2) for v in row] for row in corr],
    }


def _weekly(points: Sequence[tuple[str, float]], rate: bool) -> dict[tuple[int, int], float]:
    last: dict[tuple[int, int], tuple[str, float]] = {}
    for d, v in points:
        if not rate and v <= 0:
            continue
        iso = dt.date.fromisoformat(d).isocalendar()
        if (iso.year, iso.week) not in last or d > last[(iso.year, iso.week)][0]:
            last[(iso.year, iso.week)] = (d, v)
    weeks = sorted(last.items(), key=lambda kv: kv[1][0])
    return {
        k: (v - p) if rate else math.log(v / p)
        for (_, (_, p)), (k, (_, v)) in itertools.pairwise(weeks)
    }


def sensitivities(
    store: KernelStore,
    ticker: str,
    on: str,
    weekly: dict[tuple[str, str], dict[tuple[int, int], float]] | None = None,
) -> dict[str, tuple[float, float, int]]:
    """Weekly OLS beta, r² and weeks of the name on each macro series over one year. A caller
    with many names passes one ``weekly``, so each macro series is read once per window."""
    weekly = {} if weekly is None else weekly
    prices = closes(store, ticker, on)
    if not prices:
        return {}
    cutoff = (
        dt.date.fromisoformat(prices[-1][0]) - dt.timedelta(days=MACRO_LOOKBACK_DAYS)
    ).isoformat()
    mine = _weekly([p for p in prices if p[0] >= cutoff], rate=False)
    if len(mine) < MIN_WEEKS:
        return {}
    out: dict[str, tuple[float, float, int]] = {}
    for sid in MACRO:
        if (sid, cutoff) not in weekly:
            points = [
                (str(r["observed_on"]), float(r["value"]))
                for r in store.series(f"macro:{sid}", start=cutoff, end=on)
                if r["value"] is not None
            ]
            weekly[sid, cutoff] = _weekly(points, rate=sid in RATES)
        theirs = weekly[sid, cutoff]
        common = sorted(set(mine) & set(theirs))
        if len(theirs) < MIN_WEEKS or len(common) < MIN_WEEKS:
            continue
        xs, ys = np.array([theirs[k] for k in common]), np.array([mine[k] for k in common])
        var_x, var_y = float(((xs - xs.mean()) ** 2).sum()), float(((ys - ys.mean()) ** 2).sum())
        if var_x <= 0:
            continue
        cov = float(((xs - xs.mean()) * (ys - ys.mean())).sum())
        r2 = min(max(cov * cov / (var_x * var_y), 0.0), 1.0) if var_y > 0 else 0.0
        out[sid] = (cov / var_x, r2, len(common))
    return out


def macro_shocks(store: KernelStore, weights: Mapping[str, float], on: str) -> dict[str, Any]:
    """Book return under each scenario from the qualified betas (r² ≥ 0.05, 30 weeks)."""
    risky = {t: w for t, w in weights.items() if t not in CASH and w > 0}
    weekly: dict[tuple[str, str], dict[tuple[int, int], float]] = {}
    betas = {
        t: {
            s: b
            for s, b in sensitivities(store, t, on, weekly).items()
            if b[1] >= MIN_R2 and b[2] >= MIN_N
        }
        for t in sorted(risky)
    }
    rows: list[dict[str, Any]] = []
    for sid, title, legs in SCENARIOS:
        impacts: list[dict[str, Any]] = []
        for t, w in sorted(risky.items()):
            total, used = 0.0, []
            for series, magnitude, _unit in legs:
                if series not in betas[t]:
                    continue
                beta = betas[t][series][0]
                leg = beta * magnitude  # bps on a points beta and pct both land in percent
                total += leg
                used.append(f"{series} {leg:+.1f}% (β {beta:+.2f})")
            if used:
                impacts.append(
                    {"ticker": t, "return_pct": total, "book_pct": w * total, "legs": used}
                )
        rows.append(
            {
                "id": sid,
                "title": title,
                "book_pct": sum(i["book_pct"] for i in impacts) if impacts else None,
                "modeled_weight_pct": sum(risky[i["ticker"]] for i in impacts) * 100,
                "detractors": sorted(
                    (i for i in impacts if i["book_pct"] < 0), key=lambda i: i["book_pct"]
                )[:3],
                "offsets": sorted(
                    (i for i in impacts if i["book_pct"] > 0), key=lambda i: -i["book_pct"]
                )[:3],
            }
        )
    have = sorted(s for s in MACRO if store.series(f"macro:{s}", end=on, latest_only=True))
    return {
        "scenarios": rows,
        "series_stored": have,
        "unmodeled": sorted(t for t, b in betas.items() if not b),
    }


def _latest(store: KernelStore, key: str, on: str) -> dict[str, Any] | None:
    got = store.series(key, end=on, latest_only=True)
    return dict(got[0]) if got else None


def dcf_flags(store: KernelStore, tickers: Iterable[str], on: str) -> dict[str, list[str]]:
    """The names whose DCF is ``unreviewed`` (left out of every DCF reading here) or
    ``cannot_judge`` (a warning: still counted, at the price its run was made with)."""
    out: dict[str, list[str]] = {"unreviewed": [], "cannot_judge": []}
    for t in sorted(tickers):
        run = dcf.latest(store, t, on)
        state = dcf.review_state(store, run, on).state if run is not None else ""
        if state in out:
            out[state].append(t)
    return out


def upside(store: KernelStore, ticker: str, on: str) -> dict[str, Any] | None:
    """Expected, base, bull and bear DCF upside to the latest close: Σ p_s (fv_s / price − 1).
    Without a usable close (``dcf.review_state``) it is to the price the run was made with.
    A share cannot lose more than its price, so each scenario stops at −100%. None for a DCF
    the owner has not reviewed (``dcf_flags`` names it)."""
    run = dcf.latest(store, ticker, on)
    review = dcf.review_state(store, run, on) if run is not None else None
    if run is None or review is None or review.state == "unreviewed":
        return None
    detail = json.loads(run["detail_json"])
    price = review.price or _positive(detail.get("inputs", {}).get("price"))
    scenarios = cast(dict[str, Any], detail.get("scenarios") or {})
    weights = cast(dict[str, float], detail.get("weights") or dcf.WEIGHTS)
    if not price or any(
        (scenarios.get(k) or {}).get("value_per_share") is None for k in dcf.WEIGHTS
    ):
        return None
    moves = {k: max(-1.0, float(scenarios[k]["value_per_share"]) / price - 1) for k in dcf.WEIGHTS}
    return {
        "cite": f"[s:{run['id']}]",
        **{f"{k}_pct": v * 100 for k, v in moves.items()},
        "expected_pct": sum(weights[k] * moves[k] for k in dcf.WEIGHTS) * 100,
    }


def margin_of_safety(store: KernelStore, weights: Mapping[str, Any], on: str) -> dict[str, Any]:
    """Passive sleeves' earnings yield less the 10-year (nominal and TIPS), cash yield, and the
    active book's weighted DCF expected upside."""
    us10, tips = _latest(store, "macro:us_10y", on), _latest(store, "macro:tips_10y", on)
    r10 = float(us10["value"]) if us10 else None
    real = float(tips["value"]) if tips else None
    labels = dict(BENCHMARKS)
    sleeve = sleeves(store, weights)
    tickers = [*labels, *sorted(t for t, s in sleeve.items() if s == "passive" and t not in labels)]
    rows: list[dict[str, Any]] = []
    spy_ey: float | None = None
    cash_yield: float | None = None
    for t in tickers:
        held = float(weights[t]["value"]) * 100 if t in weights else 0.0
        found = _latest(store, f"etf_pe:{t}", on)
        detail = cast(dict[str, Any], json.loads(found["detail_json"] or "{}") if found else {})
        pe = float(found["value"]) if found and found["value"] else None
        dist = _num(detail.get("yield_pct"))
        row: dict[str, Any] = {
            "ticker": t,
            "label": labels.get(t, t),
            "held_pct": held,
            "pe": pe,
            "basis": detail.get("basis"),
            "cite": f"[s:{found['id']}]" if found else None,
        }
        if t in CASH:
            cash_yield = dist if cash_yield is None else cash_yield
            row |= {
                "ey_pct": dist,
                "erp_pct": dist - r10 if dist is not None and r10 is not None else None,
                "real_erp_pct": dist - (r10 - real)
                if dist is not None and r10 is not None and real is not None
                else None,
            }
        else:
            ey = 100 / pe if pe else None
            spy_ey = ey if t == "SPY" else spy_ey
            row |= {
                "ey_pct": ey,
                "erp_pct": ey - r10 if ey is not None and r10 is not None else None,
                "real_erp_pct": ey - real if ey is not None and real is not None else None,
            }
        rows.append(row)
    active = {t: float(r["value"]) for t, r in weights.items() if sleeve[t] == "active"}
    got = {t: upside(store, t, on) for t in sorted(active)}
    modeled = {t: active[t] for t, u in got.items() if u is not None}
    weight = sum(modeled.values())
    expected = (
        sum(w * cast(dict[str, float], got[t])["expected_pct"] for t, w in modeled.items()) / weight
        if weight
        else None
    )
    bear = (
        sum(w * cast(dict[str, float], got[t])["bear_pct"] for t, w in modeled.items()) / weight
        if weight
        else None
    )
    return {
        "us_10y_pct": r10,
        "tips_10y_pct": real,
        "rates_cite": " ".join(f"[s:{r['id']}]" for r in (us10, tips) if r),
        "cash_yield_pct": cash_yield,
        "cash_real_yield_pct": cash_yield - (r10 - real)
        if cash_yield is not None and r10 is not None and real is not None
        else None,
        "passive": rows,
        "active": {
            "weight_pct": sum(active.values()) * 100,
            "modeled_pct": weight * 100,
            "expected_upside_pct": expected,
            "bear_pct": bear,
            "spread_vs_spy_ey_pp": expected - spy_ey
            if expected is not None and spy_ey is not None
            else None,
            "names": {t: u for t, u in got.items() if u},
            "dcf_flags": dcf_flags(store, active, on),
        },
    }


def look_through(store: KernelStore, weights: Mapping[str, Any], on: str) -> dict[str, Any]:
    """ETF look-through from stored constituent weights (``holding:<ETF>:<name>``); revenue
    geography is its own section (``revenue_geography``)."""
    direct = {t: float(r["value"]) for t, r in weights.items()}
    through: dict[str, float] = {}
    countries: dict[str, float] = {}
    covered: list[str] = []
    for fund, w in direct.items():
        keys = [k for k in store.series_keys(fund, "weight") if k.startswith(f"holding:{fund}:")]
        if not keys:
            continue
        covered.append(fund)
        rows = {key: _latest(store, key, on) for key in keys}
        # Only the ETF's latest snapshot counts: a holding absent from it has left the fund.
        snapshot = max((r["observed_on"] for r in rows.values() if r), default="")
        for key, row in rows.items():
            if row and row["value"] and row["observed_on"] == snapshot:
                name = key.split(":", 2)[2]
                if (held := issuers.kernel_ticker(name)) in direct:
                    name = held  # a fund's GOOG is the book's GOOGL
                through[name] = through.get(name, 0.0) + w * float(row["value"])
                country = str(json.loads(row["detail_json"] or "{}").get("country") or "unknown")
                countries[country] = countries.get(country, 0.0) + w * float(row["value"])
    overlap: list[dict[str, Any]] = [
        {"ticker": t, "direct_pct": direct.get(t, 0.0) * 100, "via_etf_pct": v * 100}
        for t, v in sorted(through.items(), key=lambda kv: -(direct.get(kv[0], 0.0) + kv[1]))[:15]
    ]
    passive = [t for t in direct if is_etf(t, weights[t]) and t not in CASH]
    return {
        "etfs_covered": covered,
        "etfs_missing": sorted(set(passive) - set(covered)),
        "overlap": overlap,
        "countries_pct": {k: v * 100 for k, v in sorted(countries.items(), key=lambda kv: -kv[1])},
    }


# --- tax funding ladder ----------------------------------------------------------------------


TAX_FILE = Path("data") / "tax_profile.json"


def tax_path(root: Path | None) -> Path | None:
    """The owner's tax profile: ``data/tax_profile.json`` in the checkout that holds the
    thesis root (``micro_thesis/holdings``), or in ``root`` itself when it has ``data/``."""
    repo = _repo(root)
    return repo / TAX_FILE if repo else None


def tax_profile(root: Path | None, path: Path | None = None) -> dict[str, Any]:
    """The rates from ``path`` (default ``tax_path(root)``); a missing or unreadable file
    keeps the defaults and says so (``default`` true), never silently."""
    path = path or tax_path(root)
    profile: dict[str, Any] = dict(TAX_DEFAULT) | {
        "source": f"default rates: no {TAX_FILE}",
        "default": True,
    }
    if path and path.is_file():
        try:
            raw = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return profile | {"source": f"default rates: {TAX_FILE} unreadable"}
        if isinstance(raw, dict):
            for key in TAX_DEFAULT:
                value = _num(cast(dict[str, object], raw).get(key))
                profile[key] = value if value is not None else profile[key]
            profile |= {"source": str(TAX_FILE), "default": False}
    profile["st"] = profile["federal_ordinary_rate"] + profile["niit_rate"] + profile["state_rate"]
    profile["lt"] = profile["federal_lt_rate"] + profile["niit_rate"] + profile["state_rate"]
    return profile


def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        got = float(value)
    except ValueError:
        return None
    return got if math.isfinite(got) else None


def long_term_date(acquired: dt.date) -> dt.date:
    try:
        anniversary = acquired.replace(year=acquired.year + 1)
    except ValueError:
        anniversary = dt.date(acquired.year + 1, 3, 1)
    return anniversary + dt.timedelta(days=1)


def _lots(fills: Sequence[Mapping[str, Any]], live: float) -> tuple[list[list[Any]], list[str]]:
    """Open FIFO lots ``[acquired, quantity, cost per share]`` of one account, with the reasons
    the rebuild cannot be trusted (it must land on the live share count)."""
    reasons: list[str] = []
    lots: list[list[Any]] = []
    keyed = sorted(
        (f for f in fills if str(f.get("type") or "").lower() in ("buy", "sell", "transfer")),
        key=lambda f: (str(f.get("date")), 0 if str(f.get("type")).lower() == "buy" else 1),
    )
    for f in keyed:
        kind, qty = str(f.get("type")).lower(), abs(_num(f.get("quantity")) or 0.0)
        if qty <= 0:
            continue
        if kind == "transfer":
            reasons.append("share transfer (no basis carried)")
        elif kind == "buy":
            price = _num(f.get("price")) or (abs(_num(f.get("amount")) or 0.0) / qty or None)
            if not price:
                reasons.append("buy with no price")
                continue
            basis = price * qty + abs(_num(f.get("fees")) or 0.0)
            lots.append([dt.date.fromisoformat(str(f["date"])[:10]), qty, basis / qty])
        else:
            while qty > QTY_TOL and lots:
                take = min(lots[0][1], qty)
                qty, lots[0][1] = qty - take, lots[0][1] - take
                if lots[0][1] <= 1e-9:
                    lots.pop(0)
            if qty > QTY_TOL:
                reasons.append("a sell predates the history window")
    if abs(sum(lot[1] for lot in lots) - live) > QTY_TOL:
        reasons.append("rebuilt lots miss the live share count")
    return lots, reasons


def tax_ladder(
    positions: Mapping[str, Any],
    transactions: Sequence[Mapping[str, Any]] | None,
    *,
    today: dt.date,
    root: Path | None = None,
    tax_file: Path | None = None,
) -> dict[str, Any]:
    """Rank each holding by tax per $1,000 raised from a standard trim. Amounts stay in memory;
    the result holds weights, fractions, days and tax per $1,000 only. A name is one holding
    across its accounts and share classes. A cash or sheltered row has the whole weight (the
    latter with its ``sheltered_share``), a taxable row only the weight in taxable accounts."""
    profile = tax_profile(root, tax_file)
    tiers: dict[str, list[dict[str, Any]]] = {
        k: []
        for k in ("cash", "sheltered", "tax_loss", "low_friction", "wait_for_lt", "unverified")
    }
    notes = (
        []
        if transactions is not None
        else ["no transaction history: position-level basis, an [LT, ST] range"]
    )
    floor = (today - dt.timedelta(days=WASH_DAYS)).isoformat()
    holdings: dict[str, list[dict[str, Any]]] = {}
    for p in roster.records(positions, "positions"):
        t = issuers.kernel_ticker(str(p.get("ticker") or ""))  # the name the book's weights use
        if not t or p.get("option_contract") or issuers.is_option_symbol(t):
            continue
        if (_num(p.get("market_value")) or 0.0) > 0:
            holdings.setdefault(t, []).append(p)
    for t, held in holdings.items():
        mv = sum(_num(p.get("market_value")) or 0.0 for p in held)
        weight = sum(_num(p.get("percent_of_portfolio")) or 0.0 for p in held)
        if t in CASH:
            tiers["cash"].append({"ticker": t, "weight_pct": weight, "per_1k": (0.0, 0.0)})
            continue
        accounts = [
            (str(p.get("ticker") or "").upper(), a)
            for p in held
            for a in cast(list[dict[str, Any]], p.get("accounts") or [])
        ]
        sheltered = sum(
            _num(a.get("market_value")) or 0.0
            for _, a in accounts
            if a.get("tax_treatment") in SHELTERED
        )
        if sheltered > 0:
            tiers["sheltered"].append(
                {
                    "ticker": t,
                    "weight_pct": weight,
                    "sheltered_share": sheltered / mv,
                    "per_1k": (0.0, 0.0),
                }
            )
        taxable = [  # (symbol, account, shares, value)
            (symbol, a, shares, worth)
            for symbol, a in accounts
            if a.get("tax_treatment") not in SHELTERED
            and (shares := _num(a.get("quantity")) or 0.0) > 0
            and (worth := _num(a.get("market_value")) or 0.0) > 0
        ]
        if not taxable:
            continue
        value = sum(worth for *_, worth in taxable)
        fraction = (
            (weight - TRIM_THRESHOLD_PCT) / weight if weight > TRIM_THRESHOLD_PCT else TRIM_FRACTION
        )
        raised = fraction * value
        symbols = {symbol for symbol, *_ in taxable}
        mine = [f for f in transactions or [] if str(f.get("ticker") or "").upper() in symbols]
        wash = any(
            str(f.get("type")).lower() == "buy" and str(f.get("date"))[:10] >= floor for f in mine
        )
        lots: list[tuple[dt.date, float, float]] = []  # acquired, value now, gain in it
        reasons: list[str] = [] if transactions is not None else ["no transaction history"]
        for symbol, a, shares, worth in taxable:
            got, why = _lots(
                [
                    f
                    for f in mine
                    if f.get("account_id") == a.get("account_id")
                    and str(f.get("ticker") or "").upper() == symbol
                ],
                shares,
            )
            price = worth / shares
            lots += [(acquired, price * qty, (price - cost) * qty) for acquired, qty, cost in got]
            reasons += why
        item: dict[str, Any] = {
            "ticker": t,
            "weight_pct": weight * min(value / mv, 1.0),
            "trim_fraction": fraction,
            "approximate": bool(reasons),
            "unverified": False,
            "tax_status": "verified" if not reasons else "approximate",
            "reasons": sorted(set(reasons)),
        }
        if not reasons:
            remaining, st, lt, st_pos, days = raised, 0.0, 0.0, 0.0, None
            for acquired, lot_value, lot_gain in sorted(lots, key=lambda lot: lot[0]):
                if remaining <= 1e-9:
                    break
                take = min(lot_value, remaining)
                remaining -= take
                gain = lot_gain * take / lot_value
                if today >= long_term_date(acquired):
                    lt += gain
                else:
                    st += gain
                    st_pos += max(gain, 0.0)
                    days = max(days or 0, (long_term_date(acquired) - today).days)
            tax = max(st, 0.0) * profile["st"] + max(lt, 0.0) * profile["lt"]
            realized, low = st + lt, tax
            high = tax
            savings = st_pos * (profile["st"] - profile["lt"]) if st_pos > 0 else None
        else:
            bases = [_num(a.get("cost_basis")) for _, a, *_ in taxable]
            if any(b is None or b <= 0 for b in bases):
                item |= {
                    "unverified": True,
                    "tax_status": "unverified",
                    "reasons": sorted({*reasons, "missing cost basis"}),
                    "per_1k": None,
                    "wash_sale_risk": False,
                    "gain_share": None,
                    "days_until_lt": None,
                    "wait_savings_per_1k": None,
                }
                tiers["unverified"].append(item)
                continue
            basis = sum(b for b in bases if b is not None)
            realized = (value - basis) * fraction
            low, high = max(realized, 0.0) * profile["lt"], max(realized, 0.0) * profile["st"]
            savings, days = None, None
        item |= {
            "per_1k": (low / raised * 1000, high / raised * 1000),
            "wash_sale_risk": wash and realized < 0,
            "gain_share": realized / raised,
            "days_until_lt": days,
            "wait_savings_per_1k": savings / raised * 1000 if savings else None,
        }
        if realized < 0:
            tiers["tax_loss"].append(item | {"per_1k": (0.0, 0.0)})
            continue
        tiers["low_friction"].append(item)
        if days is not None and 0 < days <= WAIT_DAYS and savings:
            tiers["wait_for_lt"].append(item)
    tiers["cash"].sort(key=lambda i: -i["weight_pct"])
    tiers["tax_loss"].sort(key=lambda i: i["gain_share"])
    tiers["low_friction"].sort(key=lambda i: i["per_1k"])
    tiers["wait_for_lt"].sort(key=lambda i: -(i["wait_savings_per_1k"] or 0))
    tiers["unverified"].sort(key=lambda i: -i["weight_pct"])
    footnote = (
        f"ST {profile['st'] * 100:.1f}%, LT {profile['lt'] * 100:.1f}% ({profile['source']}); "
        "FIFO lots from the tracker; wash-sale window 30 days across accounts."
    )
    return {
        "available": True,
        "tiers": tiers,
        "notes": notes,
        "profile": footnote,
        "profile_default": profile["default"],
    }


def live_tax_ladder(
    base: str | None,
    *,
    today: dt.date,
    root: Path | None,
    get: Callable[[str], dict[str, Any]] | None = None,
    tax_file: Path | None = None,
) -> dict[str, Any]:
    """The ladder from the tracker's live positions and full transaction history."""
    url = base or roster.TRACKER_URL

    def tracker(path: str) -> dict[str, Any]:
        return roster.fetch(url, path)

    fetch = get or tracker
    try:
        positions = fetch("/api/v1/portfolio/positions")
        fills: list[dict[str, Any]] = []
        cursor: str | None = ""
        while cursor is not None:
            page = fetch(
                "/api/v1/transactions?limit=1000&start_date=1990-01-01"
                + (f"&cursor={cursor}" if cursor else "")
            )
            fills += roster.records(page, "transactions")
            cursor = str(page["next_cursor"]) if page.get("next_cursor") else None
    except roster.TrackerError as error:
        return {"available": False, "reason": f"tracker unreachable: {error}"}
    return tax_ladder(positions, fills, today=today, root=root, tax_file=tax_file)


# --- rotation queue and what-if --------------------------------------------------------------


def rotation(store: KernelStore, weights: Mapping[str, Any], on: str, root: Path) -> dict[str, Any]:
    """The weakest held names (a broken case first, then the lowest DCF base upside) against
    the best unheld evaluation and watchlist names by DCF expected upside."""
    from kernel import artifacts, ask

    held: list[dict[str, Any]] = []
    for t, s in sleeves(store, weights).items():
        if s != "active":
            continue
        issuer_id = cast(int, store.issuer_id(t))
        period = ask.latest_period(store, issuer_id)
        verdict = (
            artifacts.stored_verdicts(store, issuer_id, period, thesis.get(t, root))[0].get(
                thesis.CASE
            )
            if period
            else None
        )
        held.append(
            {
                "ticker": t,
                "weight_pct": float(weights[t]["value"]) * 100,
                "case": verdict,
                "upside": upside(store, t, on),
            }
        )
    held.sort(
        key=lambda r: (r["case"] != "broken", r["upside"]["base_pct"] if r["upside"] else math.inf)
    )
    bench: list[dict[str, Any]] = []
    looked = {r["ticker"] for r in held}
    for name in roster.LISTS:
        for r in roster.owner_list(store, name):
            t = str(r["ticker"]).upper()
            looked |= {t} - set(weights)
            got = (
                upside(store, t, on)
                if t not in weights and t not in {b["ticker"] for b in bench}
                else None
            )
            if got:
                bench.append({"ticker": t, "list": name, "upside": got})
    bench.sort(key=lambda r: -r["upside"]["expected_pct"])
    return {
        "weakest": held[:5],
        "best_unheld": bench[:5],
        "dcf_flags": dcf_flags(store, looked, on),
    }


def _posture(held: Mapping[str, Any], key: str) -> float | None:
    row = held["posture"].get(key)
    return float(row["value"]) if row and row["value"] is not None else None


FUNDING = {
    "new_cash": "funded by a new-cash deposit (no implied sales)",
    "pro_rata": "funded by pro-rata reallocation (selling this fraction of every holding)",
}
SWAP_FUNDING = {
    "cash": "funded from the cash sleeve",
    "etf": "funded from the passive ETF sleeve",
    "swap": "funded by targeted trim(s)",
}
ALL_FUNDING = FUNDING | SWAP_FUNDING


def _weight_rows(
    existing: Mapping[str, Any], weights: Mapping[str, float]
) -> dict[str, dict[str, Any]]:
    return {
        t: {"value": w, "detail_json": existing[t]["detail_json"] if t in existing else None}
        for t, w in weights.items()
        if w > 0
    }


def _funding_tax(
    trims: Mapping[str, float],
    weights: Mapping[str, float],
    tax: Mapping[str, Any] | None,
    funding: str,
) -> dict[str, Any]:
    """Normalized $/1k and breakeven hurdle bps for implied trims; unverified basis never reads $0."""
    if funding == "new_cash" or not trims:
        return {
            "available": True,
            "status": "no_sale",
            "per_1k": (0.0, 0.0),
            "hurdle_bps": (0.0, 0.0),
            "has_unverified": False,
            "unverified_tickers": [],
            "legs": [],
        }
    if not tax or not tax.get("available"):
        return {
            "available": False,
            "status": "tax_unavailable",
            "reason": str((tax or {}).get("reason") or "tax ladder not supplied"),
            "per_1k": None,
            "hurdle_bps": None,
            "has_unverified": True,
            "unverified_tickers": sorted(trims),
            "legs": [],
        }
    tiers = cast(dict[str, list[dict[str, Any]]], tax.get("tiers") or {})
    cash_set = {i["ticker"] for i in tiers.get("cash", [])} | set(CASH)
    sheltered_map = {
        i["ticker"]: float(i.get("sheltered_share") or 0.0) for i in tiers.get("sheltered", [])
    }
    unv_map = {i["ticker"]: i for i in tiers.get("unverified", [])}
    tx_map = {i["ticker"]: i for k in ("tax_loss", "low_friction") for i in tiers.get(k, [])}
    legs: list[dict[str, Any]] = []
    unverified: list[str] = []
    v_wt, v_lo, v_hi = 0.0, 0.0, 0.0
    for t, dw in sorted(trims.items()):
        if t in cash_set:
            legs.append(
                {
                    "ticker": t,
                    "trim_pct": round(dw * 100, 2),
                    "status": "verified",
                    "per_1k": (0.0, 0.0),
                    "wash_sale_risk": False,
                    "days_until_lt": None,
                    "reasons": [],
                }
            )
            v_wt += dw
            continue
        sh_cap = weights.get(t, 0.0) * sheltered_map.get(t, 0.0)
        tx_take = max(0.0, dw - sh_cap)
        if tx_take <= 1e-9:
            legs.append(
                {
                    "ticker": t,
                    "trim_pct": round(dw * 100, 2),
                    "status": "verified",
                    "per_1k": (0.0, 0.0),
                    "wash_sale_risk": False,
                    "days_until_lt": None,
                    "reasons": ["sheltered sleeve"],
                }
            )
            v_wt += dw
            continue
        if t in unv_map or t not in tx_map:
            why = list(unv_map[t]["reasons"]) if t in unv_map else ["missing tax lot / basis data"]
            unverified.append(t)
            legs.append(
                {
                    "ticker": t,
                    "trim_pct": round(dw * 100, 2),
                    "status": "unverified",
                    "per_1k": None,
                    "wash_sale_risk": False,
                    "days_until_lt": None,
                    "reasons": why,
                }
            )
            continue
        row = tx_map[t]
        lo, hi = row["per_1k"]
        share = tx_take / dw
        leg_lo, leg_hi = round(lo * share, 2), round(hi * share, 2)
        v_wt, v_lo, v_hi = v_wt + dw, v_lo + dw * leg_lo, v_hi + dw * leg_hi
        legs.append(
            {
                "ticker": t,
                "trim_pct": round(dw * 100, 2),
                "status": str(
                    row.get("tax_status")
                    or ("approximate" if row.get("approximate") else "verified")
                ),
                "per_1k": (leg_lo, leg_hi),
                "wash_sale_risk": bool(row.get("wash_sale_risk")),
                "days_until_lt": row.get("days_until_lt"),
                "reasons": list(row.get("reasons") or []),
            }
        )
    if unverified:
        return {
            "available": True,
            "status": "unverified",
            "per_1k": None,
            "hurdle_bps": None,
            "has_unverified": True,
            "unverified_tickers": unverified,
            "verified_only_per_1k": (round(v_lo / v_wt, 2), round(v_hi / v_wt, 2))
            if v_wt > 0
            else None,
            "legs": legs,
        }
    total_w = sum(trims.values())
    lo, hi = (round(v_lo / total_w, 2), round(v_hi / total_w, 2)) if total_w > 0 else (0.0, 0.0)
    status = "approximate" if any(leg["status"] == "approximate" for leg in legs) else "verified"
    return {
        "available": True,
        "status": status,
        "per_1k": (lo, hi),
        "hurdle_bps": (round(lo * 10, 1), round(hi * 10, 1)),
        "has_unverified": False,
        "unverified_tickers": [],
        "legs": legs,
    }


def _swap_deltas(
    store: KernelStore,
    held_rows: Mapping[str, Any],
    weights: Mapping[str, float],
    weights_after: Mapping[str, float],
    on: str,
    root: Path | None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Before/after Euler active-risk-share, hybrid stresses, and crisis replays."""
    rows0, rows1 = _weight_rows(held_rows, weights), _weight_rows(held_rows, weights_after)
    sl0, sl1 = sleeves(store, rows0), sleeves(store, rows1)
    sh0, sh1 = risk_share(store, weights, on), risk_share(store, weights_after, on)
    if sh0.get("available") and sh1.get("available"):
        m0 = {r["ticker"]: r["risk_share_pct"] for r in sh0["rows"]}
        m1 = {r["ticker"]: r["risk_share_pct"] for r in sh1["rows"]}
        act0 = sum(
            r["risk_share_pct"]
            for r in sh0["rows"]
            if sl0.get(r["ticker"]) in ("active", "unclassified")
        )
        act1 = sum(
            r["risk_share_pct"]
            for r in sh1["rows"]
            if sl1.get(r["ticker"]) in ("active", "unclassified")
        )
        movers = sorted(
            (
                {
                    "ticker": t,
                    "before_pct": round(m0.get(t, 0.0), 2),
                    "after_pct": round(m1.get(t, 0.0), 2),
                    "delta_pp": round(m1.get(t, 0.0) - m0.get(t, 0.0), 2),
                }
                for t in {*m0, *m1}
            ),
            key=lambda r: -abs(r["delta_pp"]),
        )[:5]
        rs_delta: dict[str, Any] = {
            "available": True,
            "book_vol_before_pct": round(sh0["book_vol_pct"], 2),
            "book_vol_after_pct": round(sh1["book_vol_pct"], 2),
            "book_vol_delta_pp": round(sh1["book_vol_pct"] - sh0["book_vol_pct"], 2),
            "active_risk_before_pct": round(act0, 2),
            "active_risk_after_pct": round(act1, 2),
            "active_risk_delta_pp": round(act1 - act0, 2),
            "top_before": [
                {
                    "ticker": r["ticker"],
                    "weight_pct": round(r["weight_pct"], 2),
                    "risk_share_pct": round(r["risk_share_pct"], 2),
                }
                for r in sh0["rows"][:5]
            ],
            "top_after": [
                {
                    "ticker": r["ticker"],
                    "weight_pct": round(r["weight_pct"], 2),
                    "risk_share_pct": round(r["risk_share_pct"], 2),
                }
                for r in sh1["rows"][:5]
            ],
            "movers": movers,
        }
    else:
        rs_delta = {
            "available": False,
            "reason": sh1.get("reason") or sh0.get("reason") or "insufficient price history",
        }

    cr0, cr1 = crisis_replays(store, weights, on), crisis_replays(store, weights_after, on)
    cr_rows: list[dict[str, Any]] = []
    for a, b in zip(cr0, cr1, strict=True):
        if a.get("available") and b.get("available"):
            cr_rows.append(
                {
                    "id": a["id"],
                    "label": a["label"],
                    "available": True,
                    "book_before_pct": a["book_pct"],
                    "book_after_pct": b["book_pct"],
                    "delta_pp": round(b["book_pct"] - a["book_pct"], 2),
                    "spy_pct": a["spy_pct"],
                }
            )
        else:
            cr_rows.append(
                {
                    "id": a["id"],
                    "label": a["label"],
                    "available": False,
                    "reason": b.get("reason") or a.get("reason"),
                }
            )
    av_cr = [r for r in cr_rows if r["available"]]
    worst_cr0 = min((r["book_before_pct"] for r in av_cr), default=None)
    worst_cr1 = min((r["book_after_pct"] for r in av_cr), default=None)
    crisis_delta: dict[str, Any] = {
        "worst_before_pct": worst_cr0,
        "worst_after_pct": worst_cr1,
        "worst_delta_pp": round(worst_cr1 - worst_cr0, 2)
        if worst_cr0 is not None and worst_cr1 is not None
        else None,
        "crises": cr_rows,
    }

    def _hybrid(
        rows: Mapping[str, Any],
        sl: Mapping[str, str],
        w: Mapping[str, float],
        cr: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        mix = {
            s: sum(w[t] for t, k in sl.items() if k == s) * 100
            for s in ("passive", "active", "cash", "unclassified")
        }
        dur, grps = duration(store, rows, on, root), clusters(store, rows, on, root)
        return stresses(rows, mix, dur, grps, cr, macro_shocks(store, w, on))["hybrid"]

    hy0, hy1 = _hybrid(rows0, sl0, weights, cr0), _hybrid(rows1, sl1, weights_after, cr1)
    by0, by1 = {r["id"]: r for r in hy0}, {r["id"]: r for r in hy1}
    sc_deltas: list[dict[str, Any]] = []
    for sid in list(dict.fromkeys([*(r["id"] for r in hy0), *(r["id"] for r in hy1)])):
        a, b = by0.get(sid), by1.get(sid)
        if a and b:
            sc_deltas.append(
                {
                    "id": sid,
                    "name": b["name"],
                    "kind": b["kind"],
                    "book_before_pct": a["book_pct"],
                    "book_after_pct": b["book_pct"],
                    "book_delta_pp": round(b["book_pct"] - a["book_pct"], 2),
                    "offset_before_pct": a["offset_pct"],
                    "offset_after_pct": b["offset_pct"],
                    "offset_delta_pp": round(b["offset_pct"] - a["offset_pct"], 2),
                    "blind_spot_before": a["blind_spot"],
                    "blind_spot_after": b["blind_spot"],
                }
            )
    bs0, bs1 = sum(1 for r in hy0 if r["blind_spot"]), sum(1 for r in hy1 if r["blind_spot"])
    stress_delta: dict[str, Any] = {
        "blind_spots_before": bs0,
        "blind_spots_after": bs1,
        "blind_spot_delta": bs1 - bs0,
        "worst_before": {
            k: hy0[0][k] for k in ("id", "name", "book_pct", "offset_pct", "blind_spot")
        }
        if hy0
        else None,
        "worst_after": {
            k: hy1[0][k] for k in ("id", "name", "book_pct", "offset_pct", "blind_spot")
        }
        if hy1
        else None,
        "scenarios": sc_deltas,
    }
    return rs_delta, stress_delta, crisis_delta


def what_if(
    store: KernelStore,
    ticker: str,
    weight: float,
    on: str,
    funding: str = "new_cash",
    *,
    trim: Mapping[str, float] | None = None,
    root: Path | None = None,
    tax: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The book with ``ticker`` added by ``weight``: supports ``new_cash``, ``pro_rata``,
    sleeve funding (``cash``, ``etf``), and targeted swaps (``trim={X: w}``). Returns
    before/after volatility, Sharpe, correlations, growth tilt, sector mix, business-factor
    shifts, Euler active-risk-share delta, hybrid stress & crisis drawdown deltas, and
    normalized funding tax friction ($/1k raised, flagging unverified basis)."""
    if not 0 < weight <= 0.25:
        raise ValueError("weight must be above 0 and at most 25%")
    if trim is not None and funding == "new_cash":
        funding = "swap"
    if funding not in ALL_FUNDING:
        raise ValueError(f"funding must be one of {', '.join(ALL_FUNDING)}")
    ticker = issuers.kernel_ticker(ticker)
    held = portfolio.book(store, on)
    rows = portfolio.normalized_rows(held["weights"])
    weights = {t: float(r["value"]) for t, r in rows.items()}
    trims: dict[str, float] = {}
    if funding == "swap":
        if not trim:
            raise ValueError("swap funding requires at least one trim target")
        for raw_t, dw in trim.items():
            t = issuers.kernel_ticker(raw_t)
            if dw <= 0:
                raise ValueError(f"trim weight for {t} must be positive")
            if t == ticker:
                raise ValueError(f"cannot trim and add the same ticker ({t})")
            avail = weights.get(t, 0.0)
            if dw > avail + 1e-9:
                raise ValueError(
                    f"cannot trim {dw * 100:.1f}% of {t}; only {avail * 100:.1f}% held"
                )
            trims[t] = trims.get(t, 0.0) + dw
        if abs(sum(trims.values()) - weight) > 1e-4:
            raise ValueError(
                f"trim weights ({sum(trims.values()) * 100:.2f}%) must sum to add weight ({weight * 100:.2f}%)"
            )
    elif funding in ("cash", "etf"):
        target = "cash" if funding == "cash" else "passive"
        sl = sleeves(store, rows)
        pool = {t: w for t, w in weights.items() if sl.get(t) == target and t != ticker}
        avail = sum(pool.values())
        if avail + 1e-9 < weight:
            raise ValueError(
                f"{funding} sleeve has only {avail * 100:.1f}% available (need {weight * 100:.1f}%)"
            )
        trims = {t: weight * (w / avail) for t, w in pool.items()}
    elif funding == "pro_rata":
        trims = {t: w * weight for t, w in weights.items() if t != ticker}

    is_swap = funding in ("swap", "cash", "etf")
    if is_swap:
        weights_after = dict(weights)
        for t, dw in trims.items():
            rem = weights_after.get(t, 0.0) - dw
            if rem <= 1e-9:
                weights_after.pop(t, None)
            else:
                weights_after[t] = rem
        weights_after[ticker] = weights_after.get(ticker, 0.0) + weight
    else:
        weights_after = {t: w * (1 - weight) for t, w in weights.items()}
        weights_after[ticker] = weights_after.get(ticker, 0.0) + weight

    resulting = weights_after.get(ticker, 0.0)
    risk_free = _posture(held, "book:risk_free")
    book_tilt = _posture(held, "book:growth_tilt")
    out: dict[str, Any] = {
        "ticker": ticker,
        "weight_pct": weight * 100,
        "resulting_pct": resulting * 100,
        "zone": portfolio.zone(resulting)[0],
        "funding": ALL_FUNDING[funding],
        "funding_mode": funding,
        "trims_pct": {t: round(dw * 100, 2) for t, dw in sorted(trims.items())},
        "degraded": [],
    }
    risky = {t: w for t, w in weights.items() if w > 0}
    got = aligned({t: log_returns(closes(store, t, on)) for t in {*risky, ticker}})
    if got is None or ticker not in got[0] or len(got[0]) < 2:
        out["degraded"].append(f"no 120 shared days of closes for {ticker} against the book")
    else:
        tickers, dates, matrix, _ = got
        cols = [i for i, t in enumerate(tickers) if t != ticker]
        if is_swap:
            # Treat unpriced CASH tickers as 0.0 return so cash-funded swaps reflect true equity beta increase.
            w0_vec = np.array([weights.get(t, 0.0) for t in tickers])
            w1_vec = np.array([weights_after.get(t, 0.0) for t in tickers])
            cash0 = sum(w for t, w in weights.items() if t in CASH and t not in tickers)
            cash1 = sum(w for t, w in weights_after.items() if t in CASH and t not in tickers)
            d0, d1 = float(w0_vec.sum()) + cash0, float(w1_vec.sum()) + cash1
            book_r = matrix @ (w0_vec / d0) if d0 > 0 else np.zeros(len(dates))
            after_r = matrix @ (w1_vec / d1) if d1 > 0 else np.zeros(len(dates))
        else:
            bw = np.array([risky.get(tickers[i], 0.0) for i in cols])
            book_r = matrix[:, cols] @ (bw / bw.sum())
            cand = matrix[:, tickers.index(ticker)]
            after_r = (1 - weight) * book_r + weight * cand
        cand = matrix[:, tickers.index(ticker)]
        vol0, sharpe0 = _stats(book_r, risk_free)
        vol1, sharpe1 = _stats(after_r, risk_free)
        corrs = sorted(
            (
                (tickers[i], float(np.corrcoef(cand, matrix[:, i])[0, 1]))
                for i in cols
                if matrix[:, i].std() > 0
            ),
            key=lambda kv: -abs(kv[1]),
        )[:5]
        out |= {
            "vol_before_pct": vol0 * 100,
            "vol_after_pct": vol1 * 100,
            "sharpe_before": sharpe0,
            "sharpe_after": sharpe1,
            "observations": len(dates),
            "top_correlations": corrs,
            "sharpe_delta_bps": (sharpe1 - sharpe0) * 1e4
            if sharpe0 is not None and sharpe1 is not None
            else None,
        }
        if risk_free is None:
            out["degraded"].append("risk-free rate not stored: Sharpe not scored")

    tilt = growth_tilt(store, ticker, on)
    out["tilt_before"], out["tilt_candidate"] = book_tilt, tilt
    if book_tilt is not None and tilt is not None:
        if is_swap:
            trim_tilts = {t: (0.0 if t in CASH else growth_tilt(store, t, on)) for t in trims}
            if all(v is not None for v in trim_tilts.values()):
                out["tilt_after"] = (
                    book_tilt
                    + weight * tilt
                    - sum(dw * float(cast(float, trim_tilts[t])) for t, dw in trims.items())
                )
            else:
                out["tilt_after"] = None
                out["degraded"].append("growth tilt missing for trimmed holding")
        else:
            out["tilt_after"] = (1 - weight) * book_tilt + weight * tilt
    else:
        out["tilt_after"] = None

    sectors, out["sector_mix_after"] = book_sectors(held), None
    offset = _sector_rows(held).get(OFFSET_SECTOR)
    out["sector_offset"] = (
        {
            "label": portfolio.posture_label(f"book:sector:{OFFSET_SECTOR}"),
            "nav_pct": float(offset["value"]) * 100,
        }
        if offset is not None
        else None
    )
    if sectors:
        if is_swap:
            mix = dict(sectors)
            for t, dw in trims.items():
                sec = (
                    "Cash"
                    if t in CASH
                    else (_detail(store, t, on).get("sector") or "(unclassified)")
                )
                if sec in mix:
                    mix[sec] = max(0.0, mix[sec] - dw)
            label = (
                "Cash"
                if ticker in CASH
                else (_detail(store, ticker, on).get("sector") or "(unclassified)")
            )
            out["sector_mix_after"] = mix | {label: mix.get(label, 0.0) + weight}
        else:
            mix = {s: (1 - weight) * v for s, v in sectors.items()}
            label = _detail(store, ticker, on).get("sector") or "(unclassified)"
            out["sector_mix_after"] = mix | {label: mix.get(label, 0.0) + weight}

    vector = factors.book_vector(store, rows)
    mine = {f: float(r["value"]) for f, r in factors.current(store, ticker).items()}
    out["factor_coverage"] = {k: vector[k] for k in ("covered_weight_pct", "status")}
    if vector["vector"] and mine:
        if vector["status"] != "full":
            out["degraded"].append(
                f"business-factor loadings cover {vector['covered_weight_pct']:.1f}% of the "
                "single-name weight"
            )
        if is_swap:
            after = dict(vector["vector"])
            for t, dw in trims.items():
                if t in CASH or is_etf(t, rows[t]):  # neither is in the vector
                    continue
                for f, r in factors.current(store, t).items():
                    after[f] = max(0.0, after.get(f, 0.0) - dw * float(r["value"]))
            for f, v in mine.items():
                after[f] = after.get(f, 0.0) + weight * v
        else:
            after = {f: (1 - weight) * v for f, v in vector["vector"].items()}
            for f, v in mine.items():
                after[f] = after.get(f, 0.0) + weight * v
        shifts = ((f, after.get(f, 0.0) - vector["vector"].get(f, 0.0)) for f in after)
        out["factor_shifts"] = sorted(shifts, key=lambda kv: -abs(kv[1]))[:3]

    rs_delta, stress_delta, crisis_delta = _swap_deltas(
        store, rows, weights, weights_after, on, root
    )
    out |= {
        "risk_share_delta": rs_delta,
        "stress_delta": stress_delta,
        "crisis_delta": crisis_delta,
        "tax_friction": _funding_tax(trims, weights, tax, funding),
        "fit": fit(store, ticker, on),
    }
    return out


def _sector_rows(held: Mapping[str, Any]) -> dict[str, Any]:
    """The tracker's sector rows stored with the book (``book:sector:<name>``), from its latest
    snapshot only: a sector absent from it is no longer held."""
    rows = {k: r for k, r in held["posture"].items() if k.startswith("book:sector:")}
    day = max((str(r["observed_on"]) for r in rows.values()), default="")
    return {
        k.split(":", 2)[2]: r
        for k, r in rows.items()
        if r["value"] is not None and str(r["observed_on"]) == day
    }


def book_sectors(held: Mapping[str, Any]) -> dict[str, float]:
    """The book's sector weights as fractions of gross longs, the basis of every other weight
    here. ``OFFSET_SECTOR`` is no sector: it offsets longs above 100% of NAV on its own line."""
    gross = sum(max(0.0, float(r["value"])) for r in held["weights"].values()) or 1.0
    return {
        name: float(r["value"]) / gross
        for name, r in _sector_rows(held).items()
        if name != OFFSET_SECTOR
    }


def _detail(store: KernelStore, ticker: str, on: str) -> dict[str, Any]:
    """The latest publisher multiples for a name (``multiples:``, else an ETF's ``etf_pe:``)."""
    for key in (f"multiples:{ticker}", f"etf_pe:{ticker}"):
        row = _latest(store, key, on)
        if row is not None:
            return cast(dict[str, Any], json.loads(row["detail_json"] or "{}")) | {"id": row["id"]}
    return {}


def _ratios(store: KernelStore, ticker: str, on: str) -> dict[str, Any]:
    """A single name's ``_detail`` with a ``cite`` for every row read. When the statements are
    in another currency than the quote, the publisher's ratios are dropped (also from a row
    stored before the check) and the kernel's recent converted multiples take their place."""
    d = _detail(store, ticker, on)
    ids = [d["id"]] if d else []
    price = _latest(store, f"price:{ticker}", on)
    quote = str((price or {}).get("currency") or "USD")
    foreign = reporting_currency(ticker, quote, d.get("reporting_currency"))
    if foreign:
        d |= _no_ratios(foreign)
        floor = (dt.date.fromisoformat(on) - dt.timedelta(days=KERNEL_RATIO_DAYS)).isoformat()
        for name in KERNEL_RATIOS:
            row = _latest(store, f"valuation:{ticker}:{name}", on)
            if row and row["value"] is not None and str(row["observed_on"]) >= floor:
                d[name] = float(row["value"])
                ids.append(row["id"])
    return d | {"cite": " ".join(f"[s:{i}]" for i in ids) or None}


# --- candidate fit (legacy candidate_fit) ----------------------------------------------------


def _band(value: float, bands: Sequence[tuple[float, float]], floor: float, le: bool) -> float:
    return next((m for t, m in bands if (value <= t if le else value >= t)), floor)


def fit(store: KernelStore, ticker: str, on: str) -> dict[str, Any]:
    """How the name would sit in the book: marginal Sharpe, diversification, factor fit and
    sector fit, each a band multiplier around 1.0; a factor without inputs is a neutral 1.0
    and marks the read partial. A held name is scored against the book without itself. The
    book's Sharpe is the tracker's, or its holdings' own when ``portfolio.sync`` flagged the
    tracker's return series.
    Legacy's target factors read a positioning intent that was never set (its form is retired)
    and its ETF-overlap factor had no caller, so both were always neutral and are not scored."""
    ticker = issuers.kernel_ticker(ticker)
    held = portfolio.book(store, on)
    weights = {t: float(r["value"]) for t, r in held["weights"].items() if t != ticker}
    sharpe, rf, tilt = (
        _posture(held, k) for k in ("book:sharpe", "book:risk_free", "book:growth_tilt")
    )
    corr_row = held["posture"].get(portfolio.BOOK_CORR)
    doubted = corr_row is not None and "tracker_conflict" in json.loads(
        corr_row["detail_json"] or "{}"
    )
    sectors = book_sectors(held)
    returns = {t: log_returns(closes(store, t, on)) for t in weights}
    got = aligned({t: r for t, r in returns.items() if r})
    book: dict[str, float] = {}
    if got is not None:
        tickers, dates, matrix, _ = got
        w = np.array([max(weights.get(t, 0.0), 0.0) for t in tickers])
        w = w / w.sum() if w.sum() > 0 else np.full(len(tickers), 1 / len(tickers))
        book = dict(zip(dates, (float(x) for x in matrix @ w), strict=True))
    cand = log_returns(closes(store, ticker, on))
    days = sorted(set(cand) & set(book))
    corr = mvol = cand_sharpe = recent = delta = None
    if len(days) >= 120:
        c, b = np.array([cand[d] for d in days]), np.array([book[d] for d in days])
        cov = float(((c - c.mean()) * (b - b.mean())).mean())
        corr = cov / (c.std() * b.std()) if c.std() > 0 and b.std() > 0 else None
        mvol = cov / b.std() * math.sqrt(TRADING_DAYS) if b.std() > 0 else None
        cand_sharpe = _stats(c, rf)[1]
        if len(days) >= 120 + CORR_TREND_OBS // 2:
            cr, br = c[-CORR_TREND_OBS:], b[-CORR_TREND_OBS:]
            recent = float(np.corrcoef(cr, br)[0, 1]) if cr.std() > 0 and br.std() > 0 else None
        before, after = _stats(b, rf)[1], _stats((1 - FIT_WEIGHT) * b + FIT_WEIGHT * c, rf)[1]
        delta = (after - before) * 1e4 if before is not None and after is not None else None
        sharpe = before if doubted else sharpe
    cand_tilt = growth_tilt(store, ticker, on)
    sector = _detail(store, ticker, on).get("sector")
    rows: list[tuple[str, float, str | None]] = []
    if cand_sharpe is not None and sharpe is not None and corr is not None:
        margin, basis = cand_sharpe - sharpe * corr, " (from holdings)" if doubted else ""
        rows.append(("Marginal Sharpe", _band(margin, SHARPE_BANDS, SHARPE_FLOOR, False),
                     f"SR {cand_sharpe:+.2f} vs book {sharpe:+.2f}{basis} x corr {corr:+.2f} -> {margin:+.2f}"))  # fmt: skip
    else:
        rows.append(("Marginal Sharpe", 1.0, None))
    if corr is not None:
        extra = f" · marg vol {mvol * 100:+.1f}%/yr" if mvol is not None else ""
        rows.append(("Diversification", _band(corr, DIVERS_BANDS, DIVERS_FLOOR, True),
                     f"corr to book {corr:+.2f}{extra}"))  # fmt: skip
    else:
        rows.append(("Diversification", 1.0, None))
    if cand_tilt is not None and tilt is not None:
        align = (1.0 if tilt > 0 else -1.0 if tilt < 0 else 0.0) * cand_tilt
        mult, note = (0.88, "adds to crowding") if align >= 0.30 else (1.12, "balances the book") if align <= -0.30 else (1.0, "neutral")  # fmt: skip
        rows.append(
            ("Factor fit", mult, f"growth tilt {cand_tilt:+.2f} vs book {tilt:+.2f} ({note})")
        )
    else:
        rows.append(("Factor fit", 1.0, None))
    if sector and sectors:
        sw = sectors.get(sector, 0.0)
        mult, note = (0.88, "adds to a heavy sector") if sw >= 0.30 else (0.95, "adds to a warm sector") if sw >= 0.20 else (1.08, "under-represented sector") if sw <= 0.05 else (1.0, "balanced sector")  # fmt: skip
        rows.append(("Sector fit", mult, f"{sector} = {sw * 100:.0f}% of book ({note})"))
    else:
        rows.append(("Sector fit", 1.0, None))
    score = math.prod(m for _, m, _ in rows)
    trend = None
    if corr is not None and recent is not None:
        trend = "rising" if recent - corr >= CORR_TREND_DELTA else "falling" if recent - corr <= -CORR_TREND_DELTA else "stable"  # fmt: skip
    return {
        "ticker": ticker,
        "fit": score,
        "tone": "accretive" if score >= 1.10 else "dilutive" if score <= 0.90 else "neutral",
        "factors": [{"label": k, "multiplier": m, "detail": d or "n/a"} for k, m, d in rows],
        "partial": any(d is None for _, _, d in rows),
        "observations": len(days) if len(days) >= 120 else None,
        "sharpe_delta_bps": delta,
        "corr_trend": trend,
        "held_weight": held["weights"][ticker]["value"] if ticker in held["weights"] else None,
    }


FIT = "fit:"  # series key prefix of a stored evaluation-name fit


def save_fits(store: KernelStore, tickers: Sequence[str], on: str) -> dict[str, Any]:
    """Legacy stage 0f: each evaluation name's fit, stored once a day (``fit:<T>``, kind
    ``weight``) so the list reads it without a covariance pass per name. Funds are left out,
    as legacy left out ETF candidates."""
    rows = [
        _row(f"{FIT}{t}", t, "weight", on, got["fit"], "multiplier", "kernel.risk", got)
        for t in sorted({t.upper() for t in tickers})
        if not is_etf(t)
        for got in [fit(store, t, on)]
    ]
    store.add_series(rows)
    return {"stored": [r["ticker"] for r in rows]}


# --- tactical regime (legacy tactical_regime) ------------------------------------------------


def _sma(xs: Sequence[float], n: int) -> float | None:
    return math.fsum(xs[-n:]) / n if 0 < n <= len(xs) else None


def _slope(xs: Sequence[float], n: int, back: int = 20) -> str:
    now, then = _sma(xs, n), _sma(xs[:-back], n) if len(xs) >= n + back else None
    if now is None or then is None or then <= 0:
        return "unavailable"
    move = (now - then) / then
    return "flat" if abs(move) < 0.0025 else "rising" if move > 0 else "falling"


def rsi(xs: Sequence[float], period: int = 14) -> float | None:
    """Wilder's RSI."""
    if len(xs) < period + 1:
        return None
    moves = [b - a for a, b in itertools.pairwise(xs)]
    gain = math.fsum(max(d, 0.0) for d in moves[:period]) / period
    loss = math.fsum(max(-d, 0.0) for d in moves[:period]) / period
    for d in moves[period:]:
        gain, loss = (
            (gain * (period - 1) + max(d, 0.0)) / period,
            (loss * (period - 1) + max(-d, 0.0)) / period,
        )
    return (100.0 if gain > 0 else 50.0) if loss == 0 else 100.0 - 100.0 / (1.0 + gain / loss)


def _realized(xs: Sequence[float]) -> tuple[float | None, float | None]:
    """20-day realized volatility (%, sample) and its percentile over the last year."""
    rets = [math.log(b / a) for a, b in itertools.pairwise(xs) if a > 0 and b > 0]
    if len(xs) < 22 or len(rets) < 20:
        return None, None
    rolling = [
        float(np.std(rets[i - 20 : i], ddof=1)) * math.sqrt(TRADING_DAYS) * 100
        for i in range(max(0, len(rets) - 252 - 19) + 20, len(rets) + 1)
    ]
    if not rolling:
        return None, None
    pctl = (
        sum(v <= rolling[-1] for v in rolling) / len(rolling) * 100 if len(rolling) >= 20 else None
    )
    return rolling[-1], pctl


def technical(store: KernelStore, ticker: str, on: str, held_pct: float = 0.0) -> dict[str, Any]:
    """Trend read of one index or fund: moving averages, slopes, 52-week drawdown, RSI-14 and
    realized volatility with its one-year percentile."""
    points = closes(store, ticker, on)
    out: dict[str, Any] = {"ticker": ticker, "held_pct": held_pct, "trend": "unavailable"}
    if not points:
        return out
    xs = [c for _, c in points]
    spot, s50, s200 = xs[-1], _sma(xs, 50), _sma(xs, 200)
    high = max(xs[-252:])
    slope200 = _slope(xs, 200)
    trend = (
        "unavailable" if s50 is None or s200 is None
        else "uptrend" if spot >= s50 and spot >= s200 and s50 >= s200
        else "pullback_in_uptrend" if spot < s50 and spot >= s200
        else "uptrend_at_risk" if spot < s200 and slope200 == "rising"
        else "downtrend"
    )  # fmt: skip
    vol, pctl = _realized(xs)
    return out | {
        "as_of": points[-1][0],
        "spot": spot,
        "sma_20": _sma(xs, 20),
        "sma_50": s50,
        "sma_200": s200,
        "vs_50d_pct": (spot / s50 - 1) * 100 if s50 else None,
        "vs_200d_pct": (spot / s200 - 1) * 100 if s200 else None,
        "slope_50d": _slope(xs, 50),
        "slope_200d": slope200,
        "drawdown_52w_pct": (spot / high - 1) * 100 if high > 0 else None,
        "rsi_14": rsi(xs),
        "vol_20d_pct": vol,
        "vol_1y_pctl": pctl,
        "trend": trend,
    }


def _spread(
    long: Sequence[tuple[str, float]], short: Sequence[tuple[str, float]] | None, n: int
) -> float | None:
    if short is None:
        return (
            (long[-1][1] / long[-1 - n][1] - 1) * 100
            if len(long) > n and long[-1 - n][1] > 0
            else None
        )
    a, b = dict(long), dict(short)
    common = sorted(a.keys() & b.keys())
    if len(common) <= n or a[common[-1 - n]] <= 0 or b[common[-1 - n]] <= 0:
        return None
    end, start = common[-1], common[-1 - n]
    return (a[end] / a[start] - b[end] / b[start]) * 100


def regime(store: KernelStore, weights: Mapping[str, Any], on: str) -> dict[str, Any]:
    """The tactical market regime: the macro strip with 1-week, 1-month and 3-month moves, the
    curve slopes, VIX term structure, the HY spread against its three-year range, trend reads
    of the indexes and held funds, and the factor and sector leadership regime."""
    day = dt.date.fromisoformat(on)
    since = (day - dt.timedelta(days=1100)).isoformat()
    strip: list[dict[str, Any]] = []
    latest: dict[str, float] = {}
    hy: list[float] = []
    for sid, label, unit in STRIP:
        pts = [
            (str(r["observed_on"]), float(r["value"]))
            for r in store.series(f"macro:{sid}", start=since, end=on)
            if r["value"] is not None
        ]
        row: dict[str, Any] = {"id": sid, "label": label, "unit": unit, "value": None}
        if pts:
            end, value = pts[-1]
            latest[sid], hy = value, [v for _, v in pts] if sid == "hy_oas" else hy

            def move(
                days: int,
                end: str = end,
                value: float = value,
                pts: list[tuple[str, float]] = pts,
                unit: str = unit,
            ) -> float | None:
                cut = (dt.date.fromisoformat(end) - dt.timedelta(days=days)).isoformat()
                base = next((v for d, v in reversed(pts) if d <= cut), None)
                if base is None:
                    return None
                return (
                    (value - base) * 100
                    if unit == "bps"
                    else (value / base - 1) * 100
                    if base > 0
                    else None
                )

            row |= {"value": value, "as_of": end, "1w": move(7), "1m": move(30), "3m": move(90)}
        strip.append(row)

    def gap(a: str, b: str, scale: float = 100.0) -> float | None:
        return (latest[a] - latest[b]) * scale if a in latest and b in latest else None

    vix_slope, hy_now = gap("vix", "vix3m", 1.0), latest.get("hy_oas")
    held = {t: float(r["value"]) * 100 for t, r in weights.items() if float(r["value"]) > 0}
    funds = [
        t
        for t in sorted(held)
        if is_etf(t, weights[t]) and t not in CASH and t not in dict(BENCHMARKS[:6])
    ]
    tech = [
        technical(store, t, on, held.get(t, 0.0)) | {"label": dict(BENCHMARKS).get(t, t)}
        for t in [t for t, _ in BENCHMARKS[:6]] + funds
    ]
    cache = {t: closes(store, t, on) for t in REGIME_PROXIES}
    spreads: list[dict[str, Any]] = []
    for key, label, long, short in SPREADS:
        missing = [t for t in (long, short) if t and not cache.get(t)]
        legs = {
            f"{n}": None if missing else _spread(cache[long], cache[short] if short else None, d)
            for n, d in (("1w", 5), ("1m", 21), ("3m", 63))
        }
        spreads.append({"key": key, "label": label, "missing": missing, **legs})
    by = {s["key"]: s for s in spreads}
    defensive = [
        k
        for k in ("value_vs_growth", "low_vol_vs_mkt", "staples_rs")
        if (by[k]["1m"] or 0) > 0 and (by[k]["3m"] or 0) > 0
    ]
    mom, tech_rs = by["momentum_vs_mkt"], by["tech_rs"]
    if not any(s["1m"] is not None for s in spreads):
        factor, summary = (
            "unavailable",
            "Factor and sector proxy closes unavailable (run risk sync).",
        )
    elif len(defensive) >= 2 and (mom["1m"] is None or mom["1m"] < 0):
        factor, summary = (
            "defensive",
            f"Defensive factor regime ({', '.join(defensive)} positive over 1M & 3M; momentum lagging).",
        )
    elif (mom["1m"] or 0) > 0 and (mom["3m"] or 0) > 0 and (tech_rs["1m"] or 0) > 0:
        factor, summary = (
            "risk_on",
            "Risk-on / growth-led regime (momentum and technology leading over 1M & 3M).",
        )
    else:
        factor, summary = (
            "mixed",
            "Mixed factor regime (rotational / non-uniform leadership across 1M & 3M).",
        )
    return {
        "strip": strip,
        "slope_2s10s_bps": gap("us_10y", "us_2y"),
        "slope_2s30s_bps": gap("us_30y", "us_2y"),
        "breakeven_10y_pct": gap("us_10y", "tips_10y", 1.0),
        "vix_term_slope": vix_slope,
        "vix_curve": "unavailable" if vix_slope is None else "inverted" if vix_slope > 0 else "contango",
        "hy_oas_pct": hy_now,
        "hy_oas_pctl_3y": sum(v <= hy_now for v in hy) / len(hy) * 100 if hy_now is not None and len(hy) >= 20 else None,
        "credit": "unavailable" if hy_now is None else "funding_stress" if hy_now >= 4.0 else "widening" if hy_now >= 3.25 else "calm",
        "technical": tech,
        "spreads": spreads,
        "factor_regime": factor,
        "summary": summary,
        "missing": [s["id"] for s in strip if s["value"] is None],
    }  # fmt: skip


# --- equity duration and holding multiples (legacy index_valuation) ---------------------------


def _primary(
    sleeve: str, d: Mapping[str, Any], override: str | None
) -> tuple[str, float | None, str]:
    fwd, trl, peg, evf, ps, yld = (
        d.get(k)
        for k in ("forward_pe", "trailing_pe", "peg", "ev_to_fcf", "price_to_sales", "yield_pct")
    )
    if sleeve == "cash":
        return (
            ("Yield", yld, "0-3M T-bill / MMF yield")
            if yld is not None
            else ("N/A", None, "cash proxy")
        )
    if sleeve == "passive":
        return (
            ("Fwd P/E", fwd, "ETF forward P/E")
            if fwd
            else ("Trl P/E", trl, "ETF trailing P/E")
            if trl
            else ("Yield", yld, "ETF distribution yield")
            if yld
            else ("N/A", None, "ETF valuation unavailable")
        )
    if override:
        norm, why = override.upper(), f"thesis override ({override})"
        for tag, name, value in (
            ("EV/FCF", "EV/FCF", evf),
            ("P/S", "P/S", ps),
            ("PEG", "PEG", peg),
        ):
            if tag in norm and value is not None:
                return name, value, why
        if ("P/E" in norm or "PE" in norm) and (fwd or trl):
            return ("Fwd P/E", fwd, why) if fwd else ("Trl P/E", trl, why)
    if fwd is None or fwd > 60.0:
        lead = "P/E >60x" if fwd is not None else "no Fwd P/E"
        if evf is not None:
            return "EV/FCF", evf, f"{lead}; EV/FCF primary"
        if ps is not None:
            return "P/S", ps, f"{lead}; P/S primary"
    if fwd is not None:
        return "Fwd P/E", fwd, "forward earnings multiple"
    if trl is not None:
        return "Trl P/E", trl, "trailing earnings multiple"
    return ("PEG", peg, "PEG multiple") if peg is not None else ("N/A", None, "run risk sync")  # fmt: skip


def duration(
    store: KernelStore, weights: Mapping[str, Any], on: str, root: Path | None = None
) -> dict[str, Any]:
    """Each holding's multiples, primary multiple and DCF base and bear upside, and the book's
    equity duration: harmonic P/E of the book and the active sleeve, the median active PEG, the
    weight in >25x, 15-25x, <15x and cash, and the NAV hit of 5 turns off every >25x name."""
    weights = portfolio.normalized_rows(weights)
    sleeve = {t: "active" if s == "unclassified" else s for t, s in sleeves(store, weights).items()}
    rows: list[dict[str, Any]] = []
    tiers = {"gt_25x": 0.0, "15_25x": 0.0, "lt_15x": 0.0, "cash": 0.0}
    book_pe: list[tuple[float, float]] = []
    active_pe: list[tuple[float, float]] = []
    pegs: list[float] = []
    shock = 0.0
    waiting = dcf_flags(store, (t for t in weights if sleeve[t] == "active"), on)["unreviewed"]
    for t, r in sorted(weights.items(), key=lambda kv: (-float(kv[1]["value"]), kv[0])):
        w = float(r["value"]) * 100
        kind = sleeve[t]
        d = (_ratios if kind == "active" else _detail)(store, t, on)
        owner = thesis.get(t, root) if kind == "active" and root is not None else None
        override = owner.document.get("valuation_multiple_override") if owner else None
        name, value, why = _primary(
            kind, d, override if isinstance(override, str) and override.strip() else None
        )
        if value is None and d.get("reporting_currency"):
            why = f"reports in {d['reporting_currency']}; no converted kernel multiple stored"
        u = upside(store, t, on) if kind == "active" else None
        rows.append({"ticker": t, "sleeve": kind, "weight_pct": w, "metric": name, "value": value,
                     "reason": why, "forward_pe": d.get("forward_pe"), "trailing_pe": d.get("trailing_pe"),
                     "peg": d.get("peg"), "peg_basis": d.get("peg_basis"), "ev_to_fcf": d.get("ev_to_fcf"),
                     "price_to_sales": d.get("price_to_sales"), "revenue_growth_pct": d.get("revenue_growth_pct"),
                     "base_pct": u["base_pct"] if u else None, "bear_pct": u["bear_pct"] if u else None,
                     "dcf_unreviewed": t in waiting, "cite": d.get("cite") or (f"[s:{d['id']}]" if "id" in d else None)})  # fmt: skip
        if kind == "cash":
            tiers["cash"] += w
            continue
        pe = d.get("forward_pe") or d.get("trailing_pe")
        if pe:
            book_pe.append((w, pe))
            active_pe += [(w, pe)] if kind == "active" else []
            tier = "gt_25x" if pe > 25 else "15_25x" if pe >= 15 else "lt_15x"
            tiers[tier] += w
            shock += w * (-5.0 / pe) if pe > 25 else 0.0
        pegs += [d["peg"]] if kind == "active" and d.get("peg") is not None else []

    def harmonic(pairs: Sequence[tuple[float, float]]) -> float | None:
        return sum(w for w, _ in pairs) / sum(w / pe for w, pe in pairs) if pairs else None

    return {
        "rows": rows,
        "book_pe": harmonic(book_pe),
        "active_pe": harmonic(active_pe),
        "median_peg": float(np.median(pegs)) if pegs else None,
        "tiers_pct": tiers,
        "pe_compression_pct": shock if book_pe else None,
    }


# --- failure-mode clusters and stresses (legacy crisis_lab, positioning_report) --------------


def _repo(root: Path | None) -> Path | None:
    """The checkout holding ``data/``: the holdings folder's grandparent, or ``root`` itself."""
    if root is None:
        return None
    parents = root.resolve().parents
    return root if (root / "data").is_dir() else parents[1] if len(parents) > 1 else None


def _cluster_overrides(root: Path | None) -> dict[str, tuple[str, str]]:
    """Owner cluster assignments by kernel ticker (``GOOG.json`` is GOOGL's):
    ``data/failure_clusters.json``, then a thesis file's ``failure_cluster``."""
    out: dict[str, tuple[str, str]] = {}
    repo = _repo(root)
    try:
        raw: object = (
            json.loads((repo / "data" / "failure_clusters.json").read_text("utf-8")) if repo else {}
        )
    except (OSError, ValueError):
        raw = {}
    for k, v in cast(dict[str, Any], raw if isinstance(raw, dict) else {}).items():
        if isinstance(v, dict) and str(cast(dict[str, Any], v).get("cluster") or "").strip():
            entry = cast(dict[str, Any], v)
            out[issuers.kernel_ticker(k)] = (
                str(entry["cluster"]).strip(),
                str(entry.get("driver") or ""),
            )
        elif isinstance(v, str) and v.strip():
            out[issuers.kernel_ticker(k)] = (v.strip(), "Owner-assigned cluster")
    for path in sorted(root.glob("*.json")) if root is not None and root.is_dir() else []:
        try:
            doc: object = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            continue
        cluster = (
            cast(dict[str, Any], doc).get("failure_cluster") if isinstance(doc, dict) else None
        )
        ticker = issuers.kernel_ticker(path.stem)
        if isinstance(cluster, str) and cluster.strip() and ticker not in out:
            driver = cast(dict[str, Any], doc).get("key_driver") or "Thesis cluster assignment"
            out[ticker] = (cluster.strip(), str(driver)[:140])
    return out


def max_drawdown_2y(store: KernelStore, ticker: str, on: str) -> float | None:
    xs = np.array([c for _, c in closes(store, ticker, on)[-504:]])
    if len(xs) < 20:
        return None
    return round(float(np.min(xs / np.maximum.accumulate(xs) - 1)) * 100, 1)


def clusters(
    store: KernelStore, weights: Mapping[str, Any], on: str, root: Path | None = None
) -> list[dict[str, Any]]:
    """Every holding in one primary failure-mode cluster (weights sum to 100%), with the NAV
    hit if all its members fall to their DCF bear value (else their two-year maximum
    drawdown, else -20%; cash 0%)."""
    pos = portfolio.normalized_weights({t: float(r["value"]) for t, r in weights.items()})
    overrides, sleeve = _cluster_overrides(root), sleeves(store, weights)
    groups: dict[str, dict[str, Any]] = {}
    waiting = dcf_flags(store, pos, on)["unreviewed"]
    for t, w in sorted(((t, w * 100) for t, w in pos.items()), key=lambda kv: (-kv[1], kv[0])):
        loads = factors.current(store, t)
        top = max(loads.items(), key=lambda kv: float(kv[1]["value"]), default=None)
        cash = t in CASH or sleeve.get(t) == "cash"
        cluster, driver = (
            overrides[t] if t in overrides
            else ("T-Bills & Liquidity", "Front-end Treasury / MMF carry (beta 0)") if cash
            else FACTOR_CLUSTER.get(top[0]) or (top[0], str(json.loads(top[1]["detail_json"] or "{}").get("rationale") or top[0])[:120]) if top
            else TICKER_CLUSTER[t] if t in TICKER_CLUSTER
            else ("Broad Index & Factor ETFs", "Passive index/factor beta") if sleeve.get(t) == "passive"
            else ("Other Single-Name", "Idiosyncratic equity risk")
        )  # fmt: skip
        u = None if cash else upside(store, t, on)
        dd = None if cash or u else max_drawdown_2y(store, t, on)
        bear = 0.0 if cash else u["bear_pct"] if u else dd if dd is not None else -20.0
        g = groups.setdefault(
            cluster,
            {
                "cluster": cluster,
                "driver": driver,
                "weight_pct": 0.0,
                "bear_nav_pct": 0.0,
                "members": [],
                "dcf": 0,
                "proxy": 0,
                "unreviewed": [],
            },
        )
        g["weight_pct"] += w
        g["bear_nav_pct"] += w / 100 * bear
        g["members"].append((t, round(w, 1)))
        g["dcf" if u else "proxy"] += 0 if cash else 1
        g["unreviewed"] += [t] if t in waiting and not cash else []
    out = sorted(groups.values(), key=lambda g: (-g["weight_pct"], g["cluster"]))
    for g in out:
        g["basis"] = ("Cash (0% bear)" if "Liquidity" in g["cluster"] else "DCF Bear" if g["dcf"] and not g["proxy"]
                      else "DCF Bear + 2Y DD Proxy" if g["dcf"] else "2Y Max DD Proxy")  # fmt: skip
    return out


def stresses(
    weights: Mapping[str, Any],
    mix: Mapping[str, float],
    dur: Mapping[str, Any],
    groups: Sequence[Mapping[str, Any]],
    crises: Sequence[Mapping[str, Any]],
    macro: Mapping[str, Any],
) -> dict[str, Any]:
    """The forward stress matrix (all-bear floor, the 2022 replay, the top three active names
    at their bear, the largest equity cluster -30%, 5 turns off >25x names) and the hybrid
    table: those structural shocks plus a +100bp real-yield shock and the loss-making macro
    scenarios, each with its cash and offset cushion; a hit of 8% or more with under 1%
    cushion is a blind spot. ``mix`` is in percent on the same basis as ``weights``."""
    forward: list[dict[str, Any]] = []
    waiting = ", ".join(r["ticker"] for r in dur["rows"] if r.get("dcf_unreviewed"))
    if groups:
        forward.append({"id": "all_bear_floor", "name": "All-holdings bear floor", "nav_pct": sum(g["bear_nav_pct"] for g in groups),
                        "basis": "DCF bear on active names + 2Y max DD proxy on ETFs; cash 0%" + (f"; proxy for {waiting} (DCF not reviewed)" if waiting else "")})  # fmt: skip
    c22 = next((c for c in crises if c["id"] == "bear_2022" and c["available"]), None)
    if c22:
        forward.append({"id": "replay_2022", "name": "2022 rate bear replay", "nav_pct": c22["book_pct"],
                        "basis": f"Actual {c22['start']}->{c22['end']} path (cov {c22['coverage_pct']:.1f}%)"})  # fmt: skip
    top3 = sorted(
        (r for r in dur["rows"] if r["sleeve"] == "active" and r["bear_pct"] is not None),
        key=lambda r: -r["weight_pct"],
    )[:3]
    if top3:
        forward.append({"id": "top3_active_bear", "name": "Top-3 active hit bear", "nav_pct": sum(r["weight_pct"] / 100 * r["bear_pct"] for r in top3),
                        "basis": f"{'+'.join(r['ticker'] for r in top3)} ({sum(r['weight_pct'] for r in top3):.1f}% wt) hit DCF bear; rest flat" + (f"; {waiting} left out (DCF not reviewed)" if waiting else "")})  # fmt: skip
    top = next((g for g in groups if "T-Bills" not in g["cluster"] and g["weight_pct"] > 0), None)
    if top:
        forward.append({"id": "top_cluster_30", "name": f"{top['cluster']} -30%", "nav_pct": -0.30 * top["weight_pct"],
                        "basis": f"{top['weight_pct']:.1f}% cluster drops 30% on a shared factor shock"})  # fmt: skip
    tiers = dur["tiers_pct"]
    if dur["pe_compression_pct"] is not None and tiers["gt_25x"] > 0:
        forward.append({"id": "pe_compression_5x", "name": "-5x P/E on >25x names", "nav_pct": dur["pe_compression_pct"],
                        "basis": f"{tiers['gt_25x']:.1f}% of the book above 25x forward P/E de-rates by 5 turns"})  # fmt: skip
    gross = sum(max(0.0, float(r["value"])) for r in weights.values()) or 1.0
    cash = max(0.0, mix.get("cash", 0.0)) / gross
    risky = max(0.0, 100.0 - cash)

    def ballast(hit: float) -> float:
        return (
            0.0
            if hit >= 0 or cash <= 0 or risky <= 0
            else round(cash / 100 * -(hit / (risky / 100)), 2)
        )

    rows: list[dict[str, Any]] = []
    if sum(tiers.values()) > 0:
        hit = round(-(tiers["gt_25x"] * 0.18 + tiers["15_25x"] * 0.08 + tiers["lt_15x"] * 0.04), 2)
        rows.append({"id": "real_yield_plus_100bp", "name": "+100bp real yields / duration", "kind": "structural", "book_pct": hit,
                     "offset_pct": ballast(hit), "hit": f">25x P/E tier ({tiers['gt_25x']:.1f}% wt)",
                     "analog": "2022 rate bear / 2023 term-premium selloff", "modeled_pct": sum(tiers.values())})  # fmt: skip
    for f in forward:
        if f["id"] != "replay_2022":
            rows.append({"id": f["id"], "name": f["name"], "kind": "structural", "book_pct": round(f["nav_pct"], 2),
                         "offset_pct": ballast(f["nav_pct"]), "hit": f["basis"][:72],
                         "analog": "Structural cluster / valuation shock", "modeled_pct": sum(g["weight_pct"] for g in groups)})  # fmt: skip
    for s in macro["scenarios"]:
        impact = s["book_pct"]
        if impact is None or (impact >= 0 and s["id"] not in ("fed_hikes_25bps", "recession_2026")):
            continue
        offset = round(sum(max(0.0, o["book_pct"]) for o in s["offsets"]) + ballast(impact), 2)
        rows.append({"id": s["id"], "name": s["title"], "kind": "empirical", "book_pct": round(impact, 2), "offset_pct": offset,
                     "hit": "Drags: " + (", ".join(d["ticker"] for d in s["detractors"]) or "broad book"),
                     "analog": ANALOGS.get(s["id"], ""), "modeled_pct": s["modeled_weight_pct"]})  # fmt: skip
    for r in rows:
        r["blind_spot"] = r["book_pct"] <= BLIND_SPOT_PCT and r["offset_pct"] < 1.0
    rows.sort(key=lambda r: (not r["blind_spot"], r["book_pct"], r["id"]))
    return {"forward": forward, "hybrid": rows[:8]}


# --- revenue geography (legacy exposure) -----------------------------------------------------


def revenue_geography(store: KernelStore, weights: Mapping[str, Any], on: str) -> dict[str, Any]:
    """The active book's revenue by disclosed area and by currency, as % of the whole book
    (weight x each name's latest annual mix); a name with no usable mix is unattributed with
    its reason, never rescaled away. Each held fund's country basket from its snapshot."""
    sleeve = sleeves(store, weights)
    shares: dict[str, float] = {}
    money: dict[str, float] = {}
    names: dict[str, dict[str, Any]] = {}
    unattributed: dict[str, str] = {}
    for t, r in sorted(weights.items()):
        w = float(r["value"])
        if w <= 0 or sleeve[t] not in ("active", "unclassified"):
            continue
        got = geography.mix(store, t)
        if got is None or not got["shares"]:
            unattributed[t] = (
                got["reason"] if got else "no revenue-by-geography facts (run risk sync)"
            )
            continue
        names[t] = got
        for area, share in got["shares"].items():
            shares[area] = shares.get(area, 0.0) + w * share * 100
        for ccy, share in geography.currencies(got["shares"]).items():
            money[ccy] = money.get(ccy, 0.0) + w * share * 100
    baskets = []
    passive_money: dict[str, float] = {}
    for t, r in sorted(weights.items()):
        if sleeve[t] == "passive" and float(r["value"]) > 0:
            held_pct = float(r["value"]) * 100
            got = etf.overlap(store, t)
            basket_ccy = PASSIVE_CURRENCY_BASKETS.get(t.upper())
            if basket_ccy:
                passive_money[basket_ccy] = passive_money.get(basket_ccy, 0.0) + held_pct
                money[basket_ccy] = money.get(basket_ccy, 0.0) + held_pct
            baskets.append(
                {
                    "ticker": t,
                    "held_pct": held_pct,
                    "as_of": got.get("as_of"),
                    "covered_pct": got.get("observed_weight", 0.0) * 100,
                    "status": got["status"],
                    "passive_basket": basket_ccy,
                    "countries": [
                        (c, v * 100) for c, v in list(got.get("countries", {}).items())[:6]
                    ],
                }
            )
    return {
        "shares_pct": dict(sorted(shares.items(), key=lambda kv: -kv[1])),
        "currencies_pct": dict(sorted(money.items(), key=lambda kv: -kv[1])),
        "passive_currencies_pct": dict(sorted(passive_money.items(), key=lambda kv: -kv[1])),
        "unattributed": unattributed,
        "unattributed_pct": sum(float(weights[t]["value"]) for t in unattributed) * 100,
        "names": names,
        "baskets": baskets,
    }


# --- holding triage, catalysts and the PM queue (legacy positioning_report) ------------------

VERDICT = {"intact": "OK", "pressured": "WARN", "broken": "BREACH"}


def priced_in(run: Any) -> str | None:
    """The first market-implied lever against the DCF's own input."""
    for lever in cast(
        list[dict[str, Any]], json.loads(run["detail_json"] or "{}").get("levers") or []
    ):
        imp, base = _num(lever.get("implied_value")), _num(lever.get("base_value"))
        if imp is not None and base is not None and str(lever.get("unit") or "").lower() == "pct":
            return f"{(imp - base) * 100:+.1f}pp vs DCF ({imp * 100:.1f}% implied)"
        if (
            imp is not None
            and base is not None
            and str(lever.get("label") or lever.get("id") or "").strip()
        ):
            return f"{str(lever.get('label') or lever.get('id')).strip()}: {imp:.1f} vs {base:.1f}"
    return None


def catalyst(store: KernelStore, ticker: str, on: str) -> tuple[int, str] | None:
    """The next earnings date within 90 days: the publisher's date, else the kernel's own
    expected print (last year's same-quarter filing + 364 days)."""
    d = _detail(store, ticker, on)
    plan = prebrief.schedule(store, ticker)
    for day, note in ((d.get("next_earnings"), " (conf)" if d.get("earnings_confirmed") else ""),
                      (plan.expected_print if plan else None, " (est.)")):  # fmt: skip
        if day:
            delta = (dt.date.fromisoformat(str(day)) - dt.date.fromisoformat(on)).days
            if 0 <= delta <= 90:
                return delta, f"{delta}d · Earn{note}"
    return None


def targets(store: KernelStore) -> dict[str, float]:
    """Open owner target weights in percent from the typed ``decisions`` table."""
    from kernel import decisions

    return decisions.targets(store)


def triage(
    store: KernelStore,
    weights: Mapping[str, Any],
    on: str,
    *,
    root: Path | None,
    share: Mapping[str, Any],
    dur: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Thesis, sizing, valuation-percentile and catalyst flags per active holding, sorted
    breach first, then warn, then most flags. An owner target is a share of NAV, so its gap is
    taken from the NAV weight and not from the share of gross longs."""
    from kernel import artifacts, ask

    weights = portfolio.normalized_rows(weights)
    risk_by = {r["ticker"]: r["risk_share_pct"] for r in share.get("rows", [])}
    mult = {r["ticker"]: r for r in dur["rows"]}
    via: dict[str, float] = {}
    for t, r in weights.items():
        if is_etf(t, r):
            for s in etf.overlap(store, t).get("shared", []):
                via[s["ticker"]] = (
                    via.get(s["ticker"], 0.0) + float(r["value"]) * s["etf_weight"] * 100
                )
    wanted, out = targets(store), list[dict[str, Any]]()
    for t, s in sleeves(store, weights).items():
        w = float(weights[t]["value"]) * 100
        if s not in ("active", "unclassified"):
            continue
        issuer_id = store.issuer_id(t)
        period = ask.latest_period(store, issuer_id) if issuer_id is not None else None
        lines = (
            artifacts.stored_verdicts(
                store, issuer_id, period, thesis.get(t, *([root] if root else []))
            )[0]
            if period and issuer_id is not None
            else {}
        )
        verdict = VERDICT.get(lines.get(thesis.CASE, ""), "UNSCORED")
        rules = {k: v for k, v in lines.items() if k != thesis.CASE}
        look = w + via.get(t, 0.0)
        target = wanted.get(t)
        nav = float(json.loads(weights[t]["detail_json"])["raw_nav_weight"]) * 100
        gap = nav - target if target is not None else None
        pct_row, trl_row = (
            _latest(store, f"valuation:{t}:{k}", on)
            for k in ("trailing_pe_percentile", "trailing_pe")
        )
        pctl = (
            float(pct_row["value"]) * (100 if float(pct_row["value"]) <= 1 else 1)
            if pct_row
            else None
        )
        m = mult.get(t, {})
        waiting = bool(m.get("dcf_unreviewed"))
        run = None if waiting else dcf.latest(store, t, on)
        u = upside(store, t, on)
        cat = catalyst(store, t, on)
        reasons = [f"Thesis {verdict}"] if verdict in ("BREACH", "WARN") else []
        reasons += [f"Concentrated ({look:.1f}% LT)"] if w >= TRIM_PCT or look >= TRIM_PCT else []
        reasons += [f"{gap:+.1f}pp vs intent (NAV)"] if gap is not None and abs(gap) > 1.5 else []
        reasons += [f"{pctl:.0f}th pctl mult"] if pctl is not None and pctl >= 85 else []
        reasons += [f"DCF {u['base_pct']:+.0f}%"] if u and u["base_pct"] < 0 else []
        reasons += ["DCF not reviewed"] if waiting else []
        reasons += [f"Catalyst {cat[0]}d"] if cat and cat[0] <= 30 else []
        out.append({"ticker": t, "weight_pct": w, "nav_weight_pct": nav, "lookthrough_pct": look, "risk_share_pct": risk_by.get(t),
                    "multiple": "Trl P/E" if trl_row and pct_row else m.get("metric"),
                    "multiple_value": float(trl_row["value"]) if trl_row and pct_row else m.get("value"),
                    "percentile": pctl, "base_pct": u["base_pct"] if u else None,
                    "priced_in": priced_in(run) if run else None, "verdict": verdict,
                    "broken": sum(v == "broken" for v in rules.values()), "watch": sum(v == "watch" for v in rules.values()),
                    "target_pct": target, "gap_pp": gap, "zone": portfolio.zone(w / 100)[0],
                    "catalyst_days": cat[0] if cat else None, "catalyst": cat[1] if cat else None, "reasons": reasons})  # fmt: skip
    severity = {"BREACH": 0, "WARN": 1}
    out.sort(
        key=lambda r: (
            severity.get(r["verdict"], 2 if r["reasons"] else 3),
            -len(r["reasons"]),
            -r["weight_pct"],
            r["ticker"],
        )
    )
    return out


def queue(
    rows: Sequence[Mapping[str, Any]],
    hybrid: Sequence[Mapping[str, Any]],
    weights: Mapping[str, Any],
    tax: Mapping[str, Any],
    store: KernelStore,
) -> list[dict[str, str]]:
    """Up to six immediate items: breaches, blind spots, expectation or thesis watches,
    concentration, ETF overlap and unverified tax basis."""
    items = [{"severity": "bad", "category": "Thesis breach", "headline": f"Resolve {r['ticker']} ({r['weight_pct']:.1f}% wt) BREACH",
              "detail": f"{r['broken'] or 1} breached rule(s): explicit exit or re-underwrite review."} for r in rows if r["verdict"] == "BREACH"]  # fmt: skip
    blind = [s for s in hybrid if s["blind_spot"]]
    if blind:
        items.append({"severity": "bad", "category": "Macro blind spot", "headline": f"{len(blind)} unhedged stress blind spot(s): {blind[0]['name']}",
                      "detail": f"{blind[0]['book_pct']:+.1f}% NAV hit with only +{blind[0]['offset_pct']:.1f}% stabilizer offset."})  # fmt: skip
    items += [{"severity": "warn", "category": "Expectation / thesis", "headline": f"Underwrite {r['ticker']} ({r['weight_pct']:.1f}% wt)",
               "detail": " · ".join(r["reasons"][:3]) or "Flagged valuation or thesis watch."}
              for r in rows if r["verdict"] == "WARN" or ((r["percentile"] or 0) >= 85 and (r["base_pct"] or 0) < 0)]  # fmt: skip
    items += [{"severity": "warn", "category": "Concentration", "headline": f"Assess {r['ticker']} {r['lookthrough_pct']:.1f}% look-through vs 12% cap",
               "detail": f"Direct {r['weight_pct']:.1f}% wt ({r['zone']}); confirm hold-vs-trim."}
              for r in rows if r["lookthrough_pct"] >= TRIM_PCT and r["verdict"] != "BREACH"]  # fmt: skip
    active = {r["ticker"] for r in rows}
    for t, r in sorted(weights.items()):
        if is_etf(t, r):
            got = etf.overlap(store, t)
            matched = (
                sum(s["etf_weight"] for s in got.get("shared", []) if s["ticker"] in active) * 100
            )
            if matched >= 15.0:
                items.append({"severity": "warn", "category": "ETF overlap", "headline": f"{t} carries {matched:.1f}% observed active overlap",
                              "detail": "Verify whether the passive sleeve duplicates active bets."})  # fmt: skip
    tiers = cast(dict[str, list[dict[str, Any]]], tax.get("tiers") or {})
    unv = tiers.get("unverified", [])
    loose = [
        i for k, tier in tiers.items() if k != "unverified" for i in tier if i.get("approximate")
    ]
    flagged = [*unv, *loose]
    if flagged:
        tag = "Quarantined unverified" if unv else "Approximate"
        items.append({"severity": "bad" if unv else "warn", "category": "Tax verification",
                      "headline": f"Verify cost basis on {sum(i['weight_pct'] for i in flagged):.1f}% of book",
                      "detail": f"{tag} ({', '.join(i['ticker'] for i in flagged[:3])}): never assume $0 tax before a taxable trim."})  # fmt: skip
    return items[:6] or [{"severity": "ok", "category": "Posture", "headline": "No acute thesis breaches or unhedged blind spots flagged",
                          "detail": "Check the partial or unavailable sections below."}]  # fmt: skip


def band(mix: Mapping[str, float], share: Mapping[str, Any], cma: Mapping[str, Any] | None,
         hybrid: Sequence[Mapping[str, Any]], tax: Mapping[str, Any], weights: Mapping[str, Any], store: KernelStore) -> dict[str, Any]:  # fmt: skip
    """The four headline readings: active risk share against active weight, the fat-tail
    one-year 5th percentile, the worst stress (blind spots first) and $0-tax dry powder."""
    sleeve = sleeves(store, weights)
    active = (
        sum(
            r["risk_share_pct"]
            for r in share.get("rows", [])
            if sleeve.get(r["ticker"]) == "active"
        )
        if share.get("available")
        else None
    )
    tiers = cast(dict[str, list[dict[str, Any]]], tax.get("tiers") or {})
    free = None
    if tax.get("available"):
        free = (sum(i["weight_pct"] for i in tiers.get("cash", [])) + sum(i["weight_pct"] * i["sheltered_share"] for i in tiers.get("sheltered", []))
                + sum(i["weight_pct"] for i in tiers.get("tax_loss", [])))  # fmt: skip
    return {
        "active_risk_pct": active,
        "active_weight_pct": mix.get("active", 0.0),
        "tail_5th_pct": cma["student_t_tail"]["pct_5th"] if cma else None,
        "tail_1st_pct": cma["student_t_tail"]["pct_1st"] if cma else None,
        "normal_5th_pct": cma["normal_tail"]["pct_5th"] if cma else None,
        "worst": hybrid[0] if hybrid else None,
        "blind_spots": sum(1 for s in hybrid if s["blind_spot"]),
        "dry_powder_pct": free,
    }


def _same_basis(tax: dict[str, Any], gross: float) -> dict[str, Any]:
    """The tracker's live ladder with each weight as a share of the gross long book."""
    tiers = cast(dict[str, list[dict[str, Any]]], tax.get("tiers") or {})
    return tax | {
        "tiers": {
            name: [item | {"weight_pct": item["weight_pct"] / gross} for item in tier]
            for name, tier in tiers.items()
        }
    }


@market.one_history()
def report(
    store: KernelStore,
    on: str,
    root: Path,
    *,
    tracker: str | None = None,
    get: Callable[[str], dict[str, Any]] | None = None,
    tax_file: Path | None = None,
) -> dict[str, Any]:
    """Every section of the page for the weights stored on or before ``on``; ``tax_file``
    overrides the tax profile path (default ``tax_path(root)``). Every weight is a share of the
    gross long book (``portfolio.normalized_rows``); ``weight_basis`` says what that is of NAV."""
    held = portfolio.book(store, on)
    gross = sum(max(0.0, float(r["value"])) for r in held["weights"].values()) or 1.0
    rows = portfolio.normalized_rows(held["weights"])
    weights = {t: float(r["value"]) for t, r in rows.items()}
    sleeve = sleeves(store, rows)
    mix = {
        s: sum(weights[t] for t, k in sleeve.items() if k == s) * 100
        for s in ("passive", "active", "cash", "unclassified")
    }
    today = dt.date.fromisoformat(on)
    # The tracker takes seconds to send the trade history and needs no store: ask it first, and
    # work out every section that does not read the tax ladder meanwhile.
    with ThreadPoolExecutor(max_workers=1) as pool:
        ladder = pool.submit(
            live_tax_ladder, tracker, today=today, root=root, get=get, tax_file=tax_file
        )
        crises, macro = crisis_replays(store, weights, on), macro_shocks(store, weights, on)
        share = risk_share(store, weights, on)
        dur, groups = duration(store, rows, on, root), clusters(store, rows, on, root)
        stress = stresses(rows, mix, dur, groups, crises, macro)
        holdings = triage(store, rows, on, root=root, share=share, dur=dur)
        cma = portfolio.book_cma(store, on=on, n_paths=20_000)
        sections = {
            "regime": regime(store, rows, on),
            "margin_of_safety": margin_of_safety(store, rows, on),
            "down_days": down_days(store, weights, on),
            "look_through": look_through(store, rows, on),
            "geography": revenue_geography(store, rows, on),
            "rotation": rotation(store, rows, on, root),
        }
        tax = _same_basis(ladder.result(), gross)
    offset = _posture(held, "book:short_option_margin_offset")
    return sections | {
        "as_of": held["as_of"],
        "weight_basis": {
            "gross_long_nav_pct": gross * 100,
            "offset_nav_pct": None if offset is None else offset * 100,
        },
        "sleeves": mix,
        "band": band(mix, share, cma, stress["hybrid"], tax, rows, store),
        "queue": queue(holdings, stress["hybrid"], rows, tax, store),
        "duration": dur,
        "clusters": groups,
        "stresses": stress,
        "crises": crises,
        "macro": macro,
        "risk_share": share,
        "triage": holdings,
        "catalysts": sorted((h for h in holdings if h["catalyst_days"] is not None), key=lambda h: (h["catalyst_days"], h["ticker"])),
        "tax": tax,
    }  # fmt: skip
