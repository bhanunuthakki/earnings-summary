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

from kernel import market, portfolio, reader, risk, roster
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
    shared: dict[tuple[str, str], dict[tuple[int, int], float]] = {}
    first = risk.sensitivities(store, "AAA", ON, shared)
    asked: list[str] = []
    store.conn.set_trace_callback(asked.append)
    assert (
        risk.sensitivities(store, "AAA", ON, shared)
        == first
        == risk.sensitivities(store, "AAA", ON)
    )
    assert len(asked) == 1 + 1 + len(risk.MACRO)  # shared: the price only; alone: every series
    store.conn.set_trace_callback(None)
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
    signless = posture[portfolio.BOOK_CORR]  # R² alone does not say which way the book moves
    assert signless["value"] is None and "no_beta_sign" in signless["detail_json"]


def _tracker_pages(**risk_page: Any) -> dict[str, dict[str, Any]]:
    """A 102% long book: a 1.5% short call and a 0.5% margin debit bring it to 100% of NAV."""
    return {
        "/api/v1/portfolio/positions": {
            "snapshot_date": ON,
            "positions": [
                {"ticker": "AAA", "percent_of_portfolio": 61.2},
                {"ticker": "BBB", "percent_of_portfolio": 30.6},
                {"ticker": "SGOV", "percent_of_portfolio": 10.2},
                {"ticker": "AAA270115C00200000", "percent_of_portfolio": -1.5},
                {"ticker": "CUR:USD", "percent_of_portfolio": -0.5},
            ],
        },
        "/api/v1/analytics/positioning": {"positioning": {"weighted_avg_correlation_spy": 0.55}},
        "/api/v1/analytics/risk": risk_page,
    }


def _sync(store: KernelStore, **risk_page: Any) -> dict[str, Any]:
    pages = _tracker_pages(**risk_page)
    portfolio.sync(store, today=dt.date(2026, 11, 29), get=lambda path: pages[path])
    return portfolio.book(store, ON)


def test_a_102_percent_long_book_is_one_set_of_weights_on_every_card(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for t in ("AAA", "BBB"):
        store.ensure_issuer(t, list_type="portfolio")
    rng = np.random.default_rng(5)
    rows: list[dict[str, Any]] = []
    for t in ("AAA", "BBB", "SPY"):
        price = 100.0
        for day in _days("2026-01-20", 312):  # through ON
            price *= math.exp(float(rng.normal(0.0002, 0.01)))
            rows.append(_row(f"price:{t}", t, day, price))
    rows += [
        _row(f"multiples:{t}", t, ON, 30.0, "valuation")
        | {"detail_json": json.dumps({"forward_pe": 30.0})}
        for t in ("AAA", "BBB")
    ]
    store.add_series(rows)
    held = _sync(store)
    posture = held["posture"]
    assert float(posture["book:gross_long_weight"]["value"]) == pytest.approx(1.02)
    offset = posture["book:short_option_margin_offset"]
    assert float(offset["value"]) == pytest.approx(-0.02) and offset["publisher"] == portfolio.CALC
    detail = json.loads(offset["detail_json"])
    assert (detail["options"], detail["short_or_margin"]) == pytest.approx((-0.015, -0.005))
    assert float(held["weights"]["AAA"]["value"]) == pytest.approx(0.612)  # stored as published

    want = {"AAA": 60.0, "BBB": 30.0, "SGOV": 10.0}
    raw = held["weights"]
    plain = {t: float(r["value"]) for t, r in raw.items()}
    assert portfolio.normalized_weights(plain) == pytest.approx(
        {t: w / 100 for t, w in want.items()}
    )
    once = portfolio.normalized_rows(raw)
    assert json.loads(once["AAA"]["detail_json"])["raw_nav_weight"] == pytest.approx(0.612)
    assert portfolio.normalized_rows(once)["AAA"] == once["AAA"]
    assert portfolio.normalized_weights({}) == {} and portfolio.normalized_weights({"A": -1}) == {}

    cma = portfolio.book_cma(store, on=ON, n_paths=2000)
    assert cma is not None
    assert cma["modeled_weight_pct"] == pytest.approx(100.0)
    assert 0.0 <= cma["unmodeled_weight_pct"] < 1e-9
    assert cma["raw_nav_weight_pct"]["AAA"] == pytest.approx(61.2)

    # each reading alone, on the raw rows
    share = risk.risk_share(store, plain, ON)
    assert {r["ticker"]: r["weight_pct"] for r in share["rows"]} == pytest.approx(
        {"AAA": 60.0, "BBB": 30.0}
    )
    dur = risk.duration(store, raw, ON)
    assert {r["ticker"]: r["weight_pct"] for r in dur["rows"]} == pytest.approx(want)
    assert sum(dur["tiers_pct"].values()) == pytest.approx(100.0)
    triage = risk.triage(store, raw, ON, root=None, share=share, dur=dur)
    assert {r["ticker"]: r["weight_pct"] for r in triage} == pytest.approx(
        {"AAA": 60.0, "BBB": 30.0}
    )
    groups = risk.clusters(store, raw, ON)
    assert sum(g["weight_pct"] for g in groups) == pytest.approx(100.0)
    quiet: dict[str, Any] = {"scenarios": []}
    from_raw = risk.stresses(raw, {"cash": 10.2}, dur, groups, [], quiet)
    assert from_raw == risk.stresses(once, {"cash": 10.0}, dur, groups, [], quiet)

    # and all of them together
    def ladder(*_a: object, **_k: object) -> dict[str, Any]:
        cash = {"ticker": "SGOV", "weight_pct": 10.2, "per_1k": (0.0, 0.0)}
        tiers = {"cash": [cash]}
        return {
            "available": True,
            "tiers": tiers,
            "notes": [],
            "profile": "x",
            "profile_default": False,
        }

    monkeypatch.setattr(risk, "live_tax_ladder", ladder)
    got = risk.report(store, ON, tmp_path)
    assert got["sleeves"] == pytest.approx(
        {"passive": 0.0, "active": 90.0, "cash": 10.0, "unclassified": 0.0}
    )
    assert got["band"]["active_weight_pct"] == pytest.approx(90.0)
    assert got["band"]["dry_powder_pct"] == pytest.approx(10.0)
    assert got["weight_basis"] == pytest.approx(
        {"gross_long_nav_pct": 102.0, "offset_nav_pct": -2.0}
    )
    assert "102.0% of NAV" in reader.risk_page(store, tmp_path, {})


def test_stock_correlation_is_named_for_what_it_averages_and_r_agrees_with_r_squared(
    store: KernelStore,
) -> None:
    store.add_series([_row("book:correlation_spy", "BOOK", "2026-11-20", 0.5, "weight")])
    old = portfolio.book(store, "2026-11-21")["posture"]  # a database from before the new key
    assert set(old) == {portfolio.STOCK_CORR} and old[portfolio.STOCK_CORR]["value"] == 0.5
    posture = _sync(store, beta={"beta": 1.1, "r_squared": 0.81})["posture"]
    assert float(posture[portfolio.STOCK_CORR]["value"]) == 0.55
    assert float(posture[portfolio.BOOK_CORR]["value"]) == pytest.approx(0.9)
    assert "book:correlation_spy" not in posture
    html = reader.portfolio_page(store)
    for label in (
        "weighted avg stock corr vs SPY",
        "portfolio corr (r) vs SPY",
        "portfolio R² vs SPY",
    ):
        assert label in html
    assert "correlation spy" not in html
    short = _sync(store, beta={"beta": -0.4, "r_squared": 0.25})["posture"]
    assert float(short[portfolio.BOOK_CORR]["value"]) == pytest.approx(-0.5)


def test_a_withheld_drawdown_is_rebuilt_from_the_holdings_and_says_so(store: KernelStore) -> None:
    rows: list[dict[str, Any]] = []
    days = _days("2026-06-01", 180)  # through ON
    for i, day in enumerate(days):
        # AAA climbs to day 99, falls 40% by day 139, then recovers half of the fall.
        aaa = 100.0 + i if i < 100 else 199.0 * (1 - 0.01 * min(i - 99, 40))
        aaa += max(0, i - 139) * 199.0 * 0.20 / 40
        rows += [_row("price:AAA", "AAA", day, aaa), _row("price:SPY", "SPY", day, aaa * 3)]
        rows.append(_row("price:BBB", "BBB", day, 50.0))
    rows += [_row(f"weight:{t}", "BOOK", days[0], w, "weight") for t, w in (("AAA", 1.0),)]
    store.add_series(rows)
    codes = ["error_budget_exceeded"]
    withheld = {
        "max_drawdown_pct": None,
        "current_drawdown_pct": None,
        "calculation_reason_codes": codes,
    }
    posture = _sync(store, drawdown=withheld)["posture"]
    deepest, now = posture["book:max_drawdown"], posture["book:current_drawdown"]
    assert float(deepest["value"]) == pytest.approx(-0.40)
    assert float(now["value"]) == pytest.approx(-0.20)
    for row in (deepest, now):
        detail = json.loads(row["detail_json"])
        assert row["publisher"] == "kernel.portfolio"
        assert detail["basis"] == "holdings_reconstructed_fallback"
        assert detail["tracker_reason_codes"] == codes and detail["window_end"] == ON
    assert float(posture[portfolio.BOOK_CORR]["value"]) == pytest.approx(1.0)  # no R²: the curve's
    html = reader.portfolio_page(store)
    assert "rebuilt from holdings" in html and "error_budget_exceeded" in html
    stated = _sync(store, drawdown={"max_drawdown_pct": -12.5, "current_drawdown_pct": -3.0})
    assert float(stated["posture"]["book:max_drawdown"]["value"]) == pytest.approx(-0.125)
    assert stated["posture"]["book:max_drawdown"]["publisher"] == portfolio.PUBLISHER


def test_a_tracker_r_squared_the_holdings_do_not_support_is_flagged_and_replaced(
    store: KernelStore,
) -> None:
    rng = np.random.default_rng(23)
    rows: list[dict[str, Any]] = []
    price = {"AAA": 100.0, "BBB": 100.0, "SPY": 100.0, "NEW": 100.0}
    for day in _days("2026-04-01", 241):  # through ON
        market_move = float(rng.normal(0.0008, 0.01))
        for t, beta in (("AAA", 1.2), ("BBB", 1.0), ("SPY", 1.0), ("NEW", 0.5)):
            own = 0.0 if t == "SPY" else float(rng.normal(0, 0.003))
            price[t] *= math.exp(beta * market_move + own)
            rows.append(_row(f"price:{t}", t, day, price[t]))
    store.add_series(rows)
    # One day of weights is no curve: today's weights are held over the year instead.
    page = {"beta": 1.08, "r_squared": 0.25, "sharpe": -0.68, "risk_free_annual": 0.04}
    posture = _sync(store, beta=page)["posture"]
    rebuilt = float(posture[portfolio.REBUILT_R2]["value"])
    assert rebuilt > 0.9
    # 60% at 1.2 and 30% at 1.0, over a book that is 10% cash.
    assert float(posture[portfolio.REBUILT_BETA]["value"]) == pytest.approx(1.02, abs=0.05)
    detail = json.loads(posture[portfolio.REBUILT_R2]["detail_json"])
    assert detail["weights"] == "current_weights" and detail["least_covered_weight"] == 1.0
    corr = posture[portfolio.BOOK_CORR]
    assert float(corr["value"]) == pytest.approx(math.sqrt(rebuilt))  # not sqrt(0.25)
    assert json.loads(corr["detail_json"])["tracker_conflict"]["tracker_r_squared"] == 0.25
    assert float(posture["book:r_squared"]["value"]) == 0.25  # shown as published, and flagged
    for key in portfolio.TRACKER_CURVE - {"book:sortino"}:  # the page states no Sortino
        assert "in doubt" in json.loads(posture[key]["detail_json"])["label"]
    assert "label" not in json.loads(posture["book:risk_free"]["detail_json"])
    html = reader.portfolio_page(store)
    assert "portfolio R² vs SPY, tracker" in html and "R² vs SPY, rebuilt from holdings" in html
    sharpe = risk.fit(store, "NEW", ON)["factors"][0]["detail"]
    assert "(from holdings)" in sharpe and "-0.68" not in sharpe

    # A sign the holdings contradict is a conflict at any R²; a close R² is not.
    against = _sync(store, beta=page | {"beta": -1.0, "r_squared": rebuilt})["posture"]
    assert float(against[portfolio.BOOK_CORR]["value"]) == pytest.approx(math.sqrt(rebuilt))
    agreed = _sync(store, beta=page | {"r_squared": 0.81})["posture"]
    assert float(agreed[portfolio.BOOK_CORR]["value"]) == pytest.approx(0.9)
    assert "tracker_conflict" not in agreed[portfolio.BOOK_CORR]["detail_json"]
    assert "-0.68" in risk.fit(store, "NEW", ON)["factors"][0]["detail"]


def test_a_rebuilt_r_squared_needs_a_mostly_priced_book(store: KernelStore) -> None:
    rows: list[dict[str, Any]] = []
    for i, day in enumerate(_days("2026-04-01", 241)):
        rows += [_row(f"price:{t}", t, day, 100.0 + i % 7) for t in ("AAA", "SPY")]
    store.add_series(rows)
    posture = _sync(store, beta={"beta": 1.1, "r_squared": 0.25})["posture"]  # BBB has no price
    assert posture[portfolio.REBUILT_R2]["value"] is None
    assert float(posture[portfolio.BOOK_CORR]["value"]) == pytest.approx(0.5)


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


def test_sync_skips_watchlist_names(store: KernelStore) -> None:
    """Watchlist is name tracking only (``roster.PRESCRIBED['Watchlist']`` is empty): ``risk.sync``
    fetches closes, multiples and geography for evaluation names, never watchlist names."""
    roster.change(store, "evaluation", "EVAL", add=True)
    roster.change(store, "watchlist", "SEEN", add=True)
    seen_bars: list[str] = []
    seen_info: list[str] = []

    class Source:
        def quote(self, ticker: str) -> dict[str, Any]:
            return {}

        def history(self, ticker: str, start: str) -> list[tuple[str, float]]:
            return []

        def bars(self, ticker: str, start: str) -> list[market.Bar]:
            seen_bars.append(ticker)
            return [market.Bar(d, 50.0) for d in _days(start, 2)]

        def estimates(self, ticker: str) -> dict[str, list[dict[str, Any]]]:
            return {}

    def info(ticker: str) -> dict[str, Any]:
        seen_info.append(ticker)
        return {"trailingPE": 18.0}

    got = risk.sync(
        store,
        Source(),
        today=dt.date(2026, 11, 29),
        fred=lambda code, start: [],
        info=info,
    )
    assert got["status"] == "ok"
    assert "EVAL" in seen_bars and "EVAL" in seen_info
    assert "SEEN" not in seen_bars and "SEEN" not in seen_info
    assert store.series("price:SEEN") == [] and store.series("multiples:SEEN") == []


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


def test_tax_ladder_quarantines_missing_basis_and_excludes_from_dry_powder(
    store: KernelStore, tmp_path: Path
) -> None:
    positions = {
        "positions": [
            {"ticker": "SGOV", "market_value": 5000, "percent_of_portfolio": 5},
            {
                "ticker": "MISS",
                "market_value": 15000,
                "percent_of_portfolio": 15,
                "accounts": [
                    {
                        "account_id": 1,
                        "quantity": 100,
                        "market_value": 15000,
                        "tax_treatment": "taxable",
                    }
                ],
            },
        ]
    }
    out = risk.tax_ladder(positions, [], today=dt.date(2026, 11, 29), root=tmp_path)
    tiers = out["tiers"]
    assert tiers["low_friction"] == [] and tiers["tax_loss"] == []
    assert len(tiers["unverified"]) == 1
    miss = tiers["unverified"][0]
    assert miss["ticker"] == "MISS" and miss["unverified"] is True and miss["per_1k"] is None
    assert "missing cost basis" in miss["reasons"]
    _weights(store, {"SGOV": 0.05, "MISS": 0.15})
    rows = portfolio.book(store, ON)["weights"]
    bd = risk.band({"active": 15.0, "cash": 5.0}, {"available": False}, None, [], out, rows, store)
    assert bd["dry_powder_pct"] == pytest.approx(5.0)  # never counts unverified MISS as $0 tax
    q = risk.queue([], [], rows, out, store)
    assert any(i["category"] == "Tax verification" and i["severity"] == "bad" for i in q)


def _account(treatment: str, value: float, basis: float, account: int) -> dict[str, Any]:
    return {
        "account_id": account,
        "quantity": 100,
        "market_value": value,
        "cost_basis": basis,
        "tax_treatment": treatment,
    }


def test_dry_powder_counts_a_loss_held_beside_a_roth_once(
    store: KernelStore, tmp_path: Path
) -> None:
    accounts = [_account("roth", 5000, 9000, 1), _account("taxable", 5000, 9000, 2)]
    half = {"ticker": "AAA", "market_value": 10000, "percent_of_portfolio": 10}
    out = risk.tax_ladder(
        {"positions": [half | {"accounts": accounts}]},
        None,
        today=dt.date(2026, 11, 29),
        root=tmp_path,
    )
    tiers = out["tiers"]
    assert tiers["sheltered"][0]["weight_pct"] * tiers["sheltered"][0]["sheltered_share"] == 5.0
    assert [i["weight_pct"] for i in tiers["tax_loss"]] == [5.0]  # the taxable half only
    _weights(store, {"AAA": 0.10, "SGOV": 0.90})
    rows = portfolio.book(store, ON)["weights"]
    bd = risk.band({}, {"available": False}, None, [], out, rows, store)
    assert bd["dry_powder_pct"] == pytest.approx(10.0)  # was 15%


def test_tax_ladder_is_one_row_per_name_across_accounts_and_share_classes(tmp_path: Path) -> None:
    positions = {
        "positions": [
            {"ticker": "GOOGL", "market_value": 6000, "percent_of_portfolio": 6,
             "accounts": [_account("taxable", 6000, 4000, 1)]},
            {"ticker": "GOOG", "market_value": 4000, "percent_of_portfolio": 4,
             "accounts": [_account("roth", 2000, 1000, 2), _account("taxable", 2000, 1000, 3)]},
        ]
    }  # fmt: skip
    fills = [
        {"ticker": t, "account_id": a, "type": "buy", "date": day, "quantity": 100, "price": price}
        for t, a, day, price in (("GOOGL", 1, "2023-01-03", 40), ("GOOG", 3, "2022-01-03", 10))
    ]
    out = risk.tax_ladder(positions, fills, today=dt.date(2026, 11, 29), root=tmp_path)
    tiers = out["tiers"]
    assert [(i["ticker"], i["weight_pct"]) for i in tiers["sheltered"]] == [("GOOGL", 10.0)]
    assert tiers["sheltered"][0]["sheltered_share"] == pytest.approx(0.2)
    (row,) = tiers["low_friction"]
    assert row["ticker"] == "GOOGL" and row["weight_pct"] == pytest.approx(8.0)
    # A 20% trim of $8,000 is $1,600, all from the older GOOG lot: half of it is gain, at 28.1%.
    assert not row["approximate"] and row["per_1k"] == pytest.approx((140.5, 140.5))
    friction = risk._funding_tax(  # pyright: ignore[reportPrivateUsage]
        {"GOOGL": 0.04}, {"GOOGL": 0.10}, out, "swap"
    )
    # 4 points sold: 2 from the Roth at $0, 2 taxable at $140.50.
    assert friction["per_1k"] == pytest.approx((70.25, 70.25))


def test_what_if_targeted_swap_and_sleeve_funding_deltas(
    store: KernelStore, tmp_path: Path
) -> None:
    store.ensure_issuer("AAA", list_type="portfolio")
    store.ensure_issuer("NEW", list_type="evaluation")
    rows: list[dict[str, Any]] = []
    rng = np.random.default_rng(7)
    for t, drift, vol in (
        ("AAA", 0.0004, 0.015),
        ("VTI", 0.0003, 0.010),
        ("NEW", 0.0006, 0.022),
        ("SPY", 0.0003, 0.010),
    ):
        price = 100.0
        for day in _days("2022-01-01", 260) + _days("2026-01-01", 200):
            price *= math.exp(float(rng.normal(drift, vol)))
            rows.append(_row(f"price:{t}", t, day, price))
    store.add_series(rows)
    _weights(store, {"AAA": 0.40, "VTI": 0.40, "SGOV": 0.20})
    store.add_series(
        [
            _row("book:risk_free", "BOOK", ON, 0.04, "weight"),
            _row("multiples:AAA", "AAA", ON, 30.0, "valuation")
            | {"detail_json": json.dumps({"forward_pe": 30.0, "sector": "Technology"})},
            _row("multiples:NEW", "NEW", ON, 18.0, "valuation")
            | {"detail_json": json.dumps({"forward_pe": 18.0, "sector": "Industrials"})},
            _row("etf_pe:VTI", "VTI", ON, 22.0, "valuation")
            | {"detail_json": json.dumps({"forward_pe": 22.0})},
        ]
    )
    tax = risk.tax_ladder(
        {
            "positions": [
                {"ticker": "SGOV", "market_value": 20000, "percent_of_portfolio": 20},
                {
                    "ticker": "AAA",
                    "market_value": 40000,
                    "percent_of_portfolio": 40,
                    "accounts": [
                        {
                            "account_id": 1,
                            "quantity": 100,
                            "market_value": 40000,
                            "tax_treatment": "taxable",
                        }
                    ],
                },
                {
                    "ticker": "VTI",
                    "market_value": 40000,
                    "percent_of_portfolio": 40,
                    "accounts": [
                        {
                            "account_id": 1,
                            "quantity": 100,
                            "market_value": 40000,
                            "tax_treatment": "taxable",
                        }
                    ],
                },
            ]
        },
        [
            {
                "ticker": "AAA",
                "account_id": 1,
                "type": "buy",
                "date": "2024-01-02",
                "quantity": 100,
                "price": 200,
            }
        ],
        today=dt.date(2026, 11, 29),
        root=tmp_path,
    )
    # 1) Targeted swap trimming verified AAA (10%) -> NEW (10%)
    swap = risk.what_if(store, "NEW", 0.10, ON, trim={"AAA": 0.10}, root=tmp_path, tax=tax)
    assert swap["funding_mode"] == "swap" and swap["trims_pct"] == {"AAA": 10.0}
    assert swap["resulting_pct"] == pytest.approx(10.0)
    assert swap["risk_share_delta"]["available"] is True
    assert any(
        m["ticker"] == "NEW" and m["delta_pp"] > 0 for m in swap["risk_share_delta"]["movers"]
    )
    assert swap["stress_delta"]["scenarios"] and swap["crisis_delta"]["crises"]
    assert (
        swap["tax_friction"]["status"] == "verified" and not swap["tax_friction"]["has_unverified"]
    )
    assert swap["tax_friction"]["per_1k"] == pytest.approx((140.5, 140.5))
    assert "40000" not in json.dumps(swap)

    # 2) Swap funded from unverified VTI (missing basis) flags unverified, never $0
    unv_swap = risk.what_if(store, "NEW", 0.10, ON, funding="etf", root=tmp_path, tax=tax)
    assert unv_swap["trims_pct"] == {"VTI": 10.0}
    assert unv_swap["tax_friction"]["has_unverified"] is True
    assert unv_swap["tax_friction"]["per_1k"] is None
    assert unv_swap["tax_friction"]["unverified_tickers"] == ["VTI"]

    # 3) Cash-funded swap lowers cash stabilizer offset and increases vol with $0 tax
    cash_swap = risk.what_if(store, "NEW", 0.10, ON, funding="cash", root=tmp_path, tax=tax)
    assert cash_swap["trims_pct"] == {"SGOV": 10.0}
    assert cash_swap["vol_after_pct"] > cash_swap["vol_before_pct"]
    assert cash_swap["tax_friction"]["per_1k"] == (0.0, 0.0)
    assert any(s["offset_delta_pp"] < 0 for s in cash_swap["stress_delta"]["scenarios"])

    # 4) Validation guards
    with pytest.raises(ValueError, match=r"only 40\.0% held"):
        risk.what_if(store, "NEW", 0.25, ON, trim={"AAA": 0.50})
    with pytest.raises(ValueError, match="must sum"):
        risk.what_if(store, "NEW", 0.10, ON, trim={"AAA": 0.05})
    with pytest.raises(ValueError, match="cash sleeve"):
        risk.what_if(store, "NEW", 0.25, ON, funding="cash")


def test_risk_page_sections_presentation_parity_and_tax_quarantine(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.ensure_issuer("AAA", list_type="portfolio")
    rows: list[dict[str, Any]] = []
    rng = np.random.default_rng(19)
    for t in ("AAA", "VTI", "SPY", "QQQ"):
        price = 100.0
        for day in _days("2022-01-01", 260) + _days("2026-01-01", 200):
            price *= math.exp(float(rng.normal(0.0002, 0.012)))
            rows.append(_row(f"price:{t}", t, day, price))
    store.add_series(rows)
    _weights(store, {"AAA": 0.45, "VTI": 0.40, "SGOV": 0.15})
    store.add_series(
        [
            _row("multiples:AAA", "AAA", ON, 28.0, "valuation")
            | {"detail_json": json.dumps({"forward_pe": 28.0, "peg": 1.6, "ev_to_fcf": 24.0})},
            _row("etf_pe:VTI", "VTI", ON, 21.0, "valuation")
            | {"detail_json": json.dumps({"forward_pe": 21.0})},
        ]
    )
    tax = risk.tax_ladder(
        {
            "positions": [
                {"ticker": "SGOV", "market_value": 154321, "percent_of_portfolio": 15},
                {
                    "ticker": "AAA",
                    "market_value": 456789,
                    "percent_of_portfolio": 45,
                    "accounts": [
                        {
                            "account_id": 1,
                            "account_name": "Fidelity Brokerage 9988",
                            "quantity": 100,
                            "market_value": 456789,
                            "tax_treatment": "taxable",
                        }
                    ],
                },
            ]
        },
        [],
        today=dt.date(2026, 11, 29),
        root=tmp_path,
    )

    def _fake_tax(*_a: object, **_k: object) -> dict[str, Any]:
        return tax

    monkeypatch.setattr(risk, "live_tax_ladder", _fake_tax)
    html = reader.risk_page(store, tmp_path, {})
    for token in (
        "id='regimes'",
        "id='clusters'",
        "id='funding'",
        "id='holdings'",
        "PM Triage Queue",
        "<a href='#regimes'>",
        "<a href='#holdings'>",
        "STRUCTURAL",
        "Historical Crisis Reality Check (Book vs SPY)",
        "data-crisis-tab='bear_2022'",
        "<svg class='rk-svg'",
        "Crisis drawdown breakdown by holding",
        "interestfor=",
        "popovertargetaction='show'",
        "popover='hint'",
        "Equity Duration Mix",
        "All Portfolio Holdings",
        "data-hold-filter='active'",
        "data-hold-filter='passive'",
        "data-hold-filter='cash'",
        "Normalized Tax Funding Order",
        "<details class='rk-details'><summary>Per-holding tax friction details",
        "TAX UNVERIFIED",
    ):
        assert token in html, f"missing {token!r}"
    assert "456789" not in html and "154321" not in html and "Fidelity Brokerage" not in html


def test_crisis_replays_multi_regime_trough_and_named_proxies_and_currency_baskets(
    store: KernelStore,
) -> None:
    """M-71: 8 historical crisis windows with peak-to-trough drawdown and named proxies with
    direct vs proxy weight disclosure. M-72: regional currency baskets and passive ETF baskets."""
    from kernel import geography

    assert len(risk.CRISES) >= 8
    assert {
        "gfc_2008",
        "china_2015",
        "q4_2018",
        "covid_2020",
        "bull_2021",
        "bear_2022",
        "yen_2024",
        "tariff_2025",
    } <= {cid for cid, *_ in risk.CRISES}
    # 2008-09 GFC window: SPY falls then bounces slightly so trough < window return; AVGO uses SMH proxy!
    days = ["2007-10-09", "2008-11-20", "2009-03-09"]
    store.add_series(
        [
            _row("price:SPY", "SPY", days[0], 100.0),
            _row("price:SPY", "SPY", days[1], 50.0),  # -50% trough
            _row("price:SPY", "SPY", days[2], 60.0),  # -40% window end
            _row("price:SMH", "SMH", days[0], 100.0),
            _row("price:SMH", "SMH", days[1], 40.0),  # -60% trough
            _row("price:SMH", "SMH", days[2], 50.0),  # -50% window end
            _row("price:AMZN", "AMZN", days[0], 100.0),
            _row("price:AMZN", "AMZN", days[1], 60.0),
            _row("price:AMZN", "AMZN", days[2], 70.0),
        ]
    )
    got = risk.crisis_replays(store, {"AMZN": 0.5, "AVGO": 0.5}, "2026-11-27")
    gfc = next(c for c in got if c["id"] == "gfc_2008")
    assert gfc["available"] is True
    assert gfc["direct_weight_pct"] == pytest.approx(50.0)
    assert gfc["proxy_weight_pct"] == pytest.approx(50.0)
    assert gfc["proxied"] == {"AVGO": "SMH"}
    assert gfc["window_pct"] == pytest.approx(-40.0)
    assert gfc["trough_pct"] == pytest.approx(-50.0)

    # M-72: regional baskets + passive ETF currency baskets
    assert geography.currency_of("EMEA") == "EMEA_BASKET"
    assert geography.currency_of("Latin America") == "LATAM_BASKET"
    assert geography.currency_of("Greater China") == "CNY"
    _weights(store, {"VTI": 0.6, "AVDV": 0.4})
    geo = risk.revenue_geography(store, portfolio.book(store, ON)["weights"], ON)
    assert geo["passive_currencies_pct"]["USD"] == pytest.approx(60.0)
    assert geo["passive_currencies_pct"]["DEV_EX_US_BASKET"] == pytest.approx(40.0)
    assert geo["currencies_pct"]["DEV_EX_US_BASKET"] == pytest.approx(40.0)
