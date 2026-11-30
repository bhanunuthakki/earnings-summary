"""Positioning & Risk on synthetic closes: risk share, crises, macro shocks, tax ladder, what-if,
the posture picks and the page. Every expected number is worked by hand from the fixture."""

from __future__ import annotations

import datetime as dt
import json
import math
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from kernel import market, portfolio, reader, risk
from kernel.store import KernelStore

ON = "2026-11-27"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    yield kernel
    kernel.close()


def _row(
    key: str, ticker: str, day: str, value: float | None, kind: str = "price"
) -> dict[str, Any]:
    return {
        "series_key": key,
        "ticker": ticker,
        "kind": kind,
        "observed_on": day,
        "period_end": None,
        "value": value,
        "unit": "ratio",
        "currency": None,
        "publisher": "test",
        "detail_json": None,
        "captured_at": f"{day}T00:00:00+00:00",
        "supersedes_id": None,
    }


def _days(start: str, n: int) -> list[str]:
    first = dt.date.fromisoformat(start)
    return [(first + dt.timedelta(days=i)).isoformat() for i in range(n)]


def _weights(store: KernelStore, weights: dict[str, float]) -> None:
    store.add_series([_row(f"weight:{t}", "BOOK", ON, w, "weight") for t, w in weights.items()])


def test_ledoit_wolf_and_risk_share_sum_to_the_book(store: KernelStore) -> None:
    rng = np.random.default_rng(7)
    rows: list[dict[str, Any]] = []
    for t, scale in (("AAA", 0.02), ("BBB", 0.01), ("CCC", 0.015)):
        price = 100.0
        for day in _days("2025-10-01", 300):
            price *= math.exp(float(rng.normal(0, scale)))
            rows.append(_row(f"price:{t}", t, day, price))
    store.add_series(rows)
    _weights(store, {"AAA": 0.5, "BBB": 0.3, "CCC": 0.1, "SGOV": 0.1})
    out = risk.risk_share(store, {"AAA": 0.5, "BBB": 0.3, "CCC": 0.1, "SGOV": 0.1}, ON)
    assert out["available"] and out["observations"] == 252
    assert sum(r["risk_share_pct"] for r in out["rows"]) == pytest.approx(100.0)
    assert out["rows"][0]["ticker"] == "AAA" and 0 <= out["shrinkage"] <= 1
    identical = np.ones((10, 2))
    sigma, delta = risk.ledoit_wolf(identical)
    assert delta == 0.0 and not sigma.any()


def test_crisis_replay_renormalizes_and_keeps_cash_flat(store: KernelStore) -> None:
    days = _days("2022-01-03", 283)  # through 2022-10-12
    rows: list[dict[str, Any]] = []
    for i, day in enumerate(days):
        rows += [
            _row("price:SPY", "SPY", day, 100 - 20 * i / (len(days) - 1)),
            _row("price:AAA", "AAA", day, 50 - 25 * i / (len(days) - 1)),
        ]
    store.add_series(rows)
    got = risk.crisis_replays(store, {"AAA": 0.4, "SGOV": 0.4, "ZZZ": 0.2}, "2026-11-27")
    bear = next(c for c in got if c["id"] == "bear_2022")
    # AAA -50% at 40% plus flat cash at 40%: -20 points over 80% covered = -25%.
    assert bear["available"] and bear["book_pct"] == -25.0 and bear["spy_pct"] == -20.0
    assert bear["spread_bps"] == -500 and bear["coverage_pct"] == 80.0
    assert bear["missing"] == ["ZZZ"] and bear["qqq_pct"] is None
    assert bear["path"][-1] == ("2022-10-12", -25.0, -20.0)
    assert not next(c for c in got if c["id"] == "covid_2020")["available"]


def test_macro_shock_uses_the_weekly_beta(store: KernelStore) -> None:
    rows: list[dict[str, Any]] = []
    copper, name = 4.0, 100.0
    for i, day in enumerate(_days("2025-11-03", 392)):
        if dt.date.fromisoformat(day).weekday() != 4:
            continue
        move = 0.03 if i % 3 else -0.04
        copper, name = copper * math.exp(move), name * math.exp(2 * move)
        rows += [_row("macro:copper", "MACRO", day, copper), _row("price:AAA", "AAA", day, name)]
    store.add_series(rows)
    beta, r2, weeks = risk.sensitivities(store, "AAA", ON)["copper"]
    assert beta == pytest.approx(2.0) and r2 == pytest.approx(1.0) and weeks >= 30
    shocks = {s["id"]: s for s in risk.macro_shocks(store, {"AAA": 0.25}, ON)["scenarios"]}
    # Copper doubles: 2 x 100% at a quarter of the book.
    assert shocks["copper_doubles"]["book_pct"] == pytest.approx(50.0)
    assert shocks["fed_cuts_50bps"]["book_pct"] is None  # no qualified rate beta


def test_tax_ladder_fifo_tiers_and_no_amounts(tmp_path: Path) -> None:
    positions = {
        "positions": [
            {"ticker": "SGOV", "market_value": 5000, "percent_of_portfolio": 5},
            {
                "ticker": "AAA",
                "market_value": 20000,
                "percent_of_portfolio": 20,
                "accounts": [
                    {
                        "account_id": 1,
                        "quantity": 100,
                        "market_value": 10000,
                        "tax_treatment": "taxable",
                    },
                    {
                        "account_id": 2,
                        "quantity": 100,
                        "market_value": 10000,
                        "tax_treatment": "roth",
                    },
                ],
            },
            {
                "ticker": "BBB",
                "market_value": 7000,
                "percent_of_portfolio": 7,
                "accounts": [
                    {"account_id": 1, "quantity": 100, "market_value": 7000, "cost_basis": 9000}
                ],
            },
        ]
    }
    fills = [
        {
            "ticker": "AAA",
            "account_id": 1,
            "type": "buy",
            "date": "2024-01-02",
            "quantity": "60",
            "price": "50",
        },
        {
            "ticker": "AAA",
            "account_id": 1,
            "type": "buy",
            "date": "2026-10-20",
            "quantity": "40",
            "price": "80",
        },
    ]
    today = dt.date(2026, 11, 29)
    out = risk.tax_ladder(positions, fills, today=today, root=tmp_path)
    tiers = out["tiers"]
    assert [i["ticker"] for i in tiers["cash"]] == ["SGOV"]
    assert tiers["sheltered"][0]["sheltered_share"] == pytest.approx(0.5)
    aaa = tiers["low_friction"][0]
    # 20% above the 12% line trims 8/20 of 100 taxable shares: 40 from the 2024 lot at $100,
    # a $2,000 long-term gain on $4,000 raised at 15% + 3.8% + 9.3% = 28.1%.
    assert aaa["trim_fraction"] == pytest.approx(0.4) and not aaa["approximate"]
    assert aaa["per_1k"] == pytest.approx((140.5, 140.5)) and aaa["days_until_lt"] is None
    bbb = tiers["tax_loss"][0]  # no history: position basis, a loss
    assert bbb["approximate"] and bbb["per_1k"] == (0.0, 0.0)
    shown = json.dumps(out)
    assert "20000" not in shown and "9000" not in shown


def test_tax_ladder_short_term_lot_waits_for_long_term() -> None:
    positions = {
        "positions": [
            {
                "ticker": "AAA",
                "market_value": 1000,
                "percent_of_portfolio": 5,
                "accounts": [
                    {
                        "account_id": 1,
                        "quantity": 10,
                        "market_value": 1000,
                        "tax_treatment": "taxable",
                    }
                ],
            }
        ]
    }
    fills = [
        {
            "ticker": "AAA",
            "account_id": 1,
            "type": "buy",
            "date": "2025-12-20",
            "quantity": 10,
            "price": 50,
        }
    ]
    out = risk.tax_ladder(positions, fills, today=dt.date(2026, 11, 29))
    wait = out["tiers"]["wait_for_lt"][0]
    # 2 shares at $100, $100 short-term gain: ST 45.1% vs LT 28.1% saves $17 on $200 raised.
    assert wait["days_until_lt"] == 22 and wait["wait_savings_per_1k"] == pytest.approx(85.0)
    assert wait["wash_sale_risk"] is False


def test_what_if_blend_bounds_and_zone(store: KernelStore) -> None:
    rows: list[dict[str, Any]] = []
    rng = np.random.default_rng(3)
    for t in ("AAA", "BBB", "NEW"):
        price = 10.0
        for day in _days("2026-01-01", 200):
            price *= math.exp(float(rng.normal(0, 0.01)))
            rows.append(_row(f"price:{t}", t, day, price))
    store.add_series(rows)
    _weights(store, {"AAA": 0.6, "BBB": 0.3, "SGOV": 0.1})
    store.add_series([_row("book:risk_free", "BOOK", ON, 0.04, "weight")])
    out = risk.what_if(store, "aaa", 0.10, ON)
    assert out["resulting_pct"] == pytest.approx(64.0) and out["zone"] == "exceptional"
    fresh = risk.what_if(store, "NEW", 0.05, ON)
    assert fresh["resulting_pct"] == pytest.approx(5.0) and fresh["sharpe_delta_bps"] is not None
    assert len(fresh["top_correlations"]) == 2 and fresh["degraded"] == []
    with pytest.raises(ValueError, match="25%"):
        risk.what_if(store, "NEW", 0.30, ON)


def test_portfolio_sync_reads_nested_positioning_tilt_and_r_squared(store: KernelStore) -> None:
    pages = {
        "/api/v1/portfolio/positions": {
            "snapshot_date": ON,
            "positions": [
                {"ticker": "AAA", "percent_of_portfolio": 60, "name": "Aaa Inc."},
                {"ticker": "QNDX", "percent_of_portfolio": 40, "name": "Nasdaq 100 ETF"},
            ],
        },
        "/api/v1/analytics/positioning": {
            "positioning": {
                "concentration": {"top1_weight_pct": "60"},
                "correlations": [
                    {"ticker": "AAA", "weight_pct": "60", "beta_spy": 1.0, "beta_qqq": 1.5},
                    {"ticker": "QNDX", "weight_pct": "40", "beta_spy": 1.2, "beta_qqq": None},
                ],
            }
        },
        "/api/v1/analytics/risk": {"beta": {"r_squared": 0.8, "risk_free_annual": "0.0412"}},
    }
    portfolio.sync(store, today=dt.date(2026, 11, 29), get=lambda path: pages[path])
    posture = portfolio.book(store, ON)["posture"]
    assert float(posture["book:top1_weight"]["value"]) == pytest.approx(0.6)
    # QQQ leg over AAA alone (1.5); SPY leg 0.6 x 1.0 + 0.4 x 1.2 = 1.08.
    assert float(posture["book:growth_tilt"]["value"]) == pytest.approx(0.42)
    assert float(posture["book:r_squared"]["value"]) == 0.8
    assert float(posture["book:risk_free"]["value"]) == pytest.approx(0.0412)
    weights = portfolio.book(store, ON)["weights"]
    assert risk.is_etf("QNDX", weights["QNDX"]) and not risk.is_etf("AAA", weights["AAA"])


def test_sync_backfills_and_risk_page_renders(store: KernelStore, tmp_path: Path) -> None:
    class Source:
        def quote(self, ticker: str) -> dict[str, Any]:
            return {}

        def history(self, ticker: str, start: str) -> list[tuple[str, float]]:
            return [(b.day, b.close) for b in self.bars(ticker, start)]

        def bars(self, ticker: str, start: str) -> list[market.Bar]:
            return [market.Bar(d, 100.0 + dt.date.fromisoformat(d).day) for d in _days(start, 5)]

        def estimates(self, ticker: str) -> dict[str, list[dict[str, Any]]]:
            return {}

    _weights(store, {"AAA": 0.9, "SGOV": 0.1})
    got = risk.sync(
        store,
        Source(),
        today=dt.date(2026, 11, 29),
        fred=lambda code, start: [("2026-11-26", 4.5), ("2026-11-27", 4.4)],
        info=lambda t: {"trailingPE": 20.0, "yield": 0.04},
    )
    assert got["status"] == "ok"
    assert store.series("price:AAA")[0]["observed_on"] == risk.HISTORY_START
    assert float(store.series("macro:us_10y", latest_only=True)[0]["value"]) == 4.4
    again = risk.sync(
        store,
        Source(),
        today=dt.date(2026, 11, 29),
        fred=lambda c, s: [],
        info=lambda t: {"trailingPE": 20.0, "yield": 0.04},
    )
    # book (SGOV now priced), benchmarks, style and regime proxies and the Yahoo macro series
    # x 4 new days; the re-read last day is unchanged
    names = {"AAA", "SGOV", *risk.style.PROXIES, *risk.REGIME_PROXIES, *dict(risk.BENCHMARKS)}
    yahoo = sum(publisher == "yahoo" for publisher, _, _ in risk.MACRO.values())
    assert again["rows"] == (len(names) + yahoo) * 4 and len(store.series("price:AAA")) == 9
    assert json.loads(store.series("multiples:AAA")[0]["detail_json"])["trailing_pe"] == 20.0
    mos = risk.margin_of_safety(store, portfolio.book(store, ON)["weights"], "2026-11-29")
    spy = next(r for r in mos["passive"] if r["ticker"] == "SPY")
    assert spy["ey_pct"] == pytest.approx(5.0) and spy["erp_pct"] == pytest.approx(0.6)
    sgov = next(r for r in mos["passive"] if r["ticker"] == "SGOV")
    assert sgov["ey_pct"] == pytest.approx(4.0)
    page = reader.risk_page(store, tmp_path, {"t": "AAA", "w": "5"})
    assert "Margin of safety" in page and "Tax funding ladder unavailable" in page
    assert "Resulting weight" in page


def test_look_through_uses_only_the_etfs_latest_snapshot(store: KernelStore) -> None:
    old, new = "2026-10-31", "2026-11-26"
    store.add_series(
        [
            _row("holding:VXUS:AAA", "VXUS", old, 0.30, "weight"),
            _row("holding:VXUS:BBB", "VXUS", old, 0.20, "weight"),
            _row("holding:VXUS:AAA", "VXUS", new, 0.40, "weight"),
        ]
    )
    weights = {"VXUS": {"value": 0.5, "detail_json": None}}
    got = risk.look_through(store, weights, ON)
    via = {row["ticker"]: row["via_etf_pct"] for row in got["overlap"]}
    assert via == {"AAA": pytest.approx(20.0)}  # BBB left the fund in the newer snapshot
