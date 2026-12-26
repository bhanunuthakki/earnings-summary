"""One canonical ticker: share classes, option symbols and the issuer's name."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import (
    acquire,
    audit,
    dcf,
    decisions,
    etf,
    factors,
    ir_docs,
    issuers,
    journal,
    market,
    portfolio,
    risk,
    roster,
    transcripts,
    valuation,
)
from kernel.store import KernelStore
from kernel.tests.dcf_synthetic import FCFF

OPTION = "ACME270115C00200000"
DAY = "2026-12-01"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    yield kernel
    kernel.close()


def _series(key: str, ticker: str, kind: str, value: float, day: str = DAY) -> dict[str, Any]:
    return {
        "series_key": key,
        "ticker": ticker,
        "kind": kind,
        "observed_on": day,
        "value": value,
        "unit": "ratio",
        "currency": "USD",
        "publisher": "test",
        "detail_json": None,
        "captured_at": f"{day}T00:00:00+00:00",
        "supersedes_id": None,
    }


def _carried_run(store: KernelStore, value: float, day: str) -> int:
    """A legacy DCF run, stored under the other share class as the K8 import left it."""
    detail = {**dcf.run("fcff", FCFF), "source": {"kind": "legacy"}}
    row = _series("dcf:GOOG:fcff", "GOOG", "dcf", value, day)
    return store.add_series([row | {"detail_json": json.dumps(detail, default=float)}])[0]


# --- share classes ---------------------------------------------------------------------------


def test_aliases_and_option_symbols() -> None:
    assert issuers.ticker_aliases("goog") == issuers.ticker_aliases("GOOGL") == ("GOOGL", "GOOG")
    assert issuers.ticker_aliases("ACME") == ("ACME",)
    assert issuers.is_option_symbol(OPTION) and issuers.is_option_symbol(OPTION.lower())
    assert issuers.is_option_symbol("ACME  270115P00200000")  # OCC pads the root to six
    assert not any(map(issuers.is_option_symbol, ("ACME", "BRK.B", "9999.HK", "CUR:USD", "")))


def test_a_carried_share_class_dcf_is_never_orphaned(store: KernelStore) -> None:
    old = _carried_run(store, 150.0, "2026-06-01")
    assert store.series_keys("GOOGL", "dcf") == ["dcf:GOOG:fcff"]
    assert store.series_tickers("dcf") == ["GOOGL"]
    for name in ("GOOG", "GOOGL"):
        found = dcf.latest(store, name)
        assert found is not None and found["id"] == old
    edited = dcf.edit(store, "GOOG", {"exit_multiple": "14"}, on=DAY)
    assert not isinstance(edited, dict)
    assert (edited["series_key"], edited["ticker"]) == ("dcf:GOOGL:fcff", "GOOGL")
    assert json.loads(edited["detail_json"])["source"]["from_run"] == f"[s:{old}]"
    newest = dcf.latest(store, "GOOGL")
    assert newest is not None and newest["id"] == edited["id"]
    before = dcf.latest(store, "GOOGL", "2026-07-01")  # as known then: the carried run
    assert before is not None and before["id"] == old


def test_an_owner_loading_under_the_other_share_class_still_wins(store: KernelStore) -> None:
    held = _series("factor:GOOG:digital ad spend", "GOOG", "weight", 0.9)
    detail = json.dumps({"factor": "digital ad spend"})
    store.add_series([held | {"publisher": "owner", "detail_json": detail}])
    factors.edit(store, "GOOG", "AI capex/data-volume", 0.4)
    assert "factor:GOOGL:AI capex/data-volume" in store.series_keys("GOOGL", "weight")
    assert {k: r["value"] for k, r in factors.current(store, "GOOGL").items()} == {
        "digital ad spend": 0.9,
        "AI capex/data-volume": 0.4,
    }


def test_cluster_overrides_use_the_kernel_ticker(tmp_path: Path) -> None:
    root = tmp_path / "micro_thesis" / "holdings"
    root.mkdir(parents=True)
    (root / "GOOG.json").write_text(json.dumps({"failure_cluster": "Ads", "key_driver": "Search"}))
    (root / "ACME.json").write_text(json.dumps({"failure_cluster": "Widgets"}))
    assert risk._cluster_overrides(root) == {  # pyright: ignore[reportPrivateUsage]
        "ACME": ("Widgets", "Thesis cluster assignment"),
        "GOOGL": ("Ads", "Search"),
    }
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "failure_clusters.json").write_text(json.dumps({"GOOG": "Owner"}))
    assert risk._cluster_overrides(root)["GOOGL"][0] == "Owner"  # pyright: ignore[reportPrivateUsage]


def test_a_removal_and_valuation_read_the_alias(store: KernelStore) -> None:
    assert roster.change(store, "watchlist", "GOOGL", add=True)
    assert roster.change(store, "watchlist", "GOOG", add=False)
    assert roster.owner_list(store, "watchlist") == []
    store.add_series([_series("price:GOOGL", "GOOGL", "price", 200.0)])
    found = valuation.compute(store, "GOOG", dt.date.fromisoformat(DAY))
    assert found.ticker == "GOOGL" and found.rows["price"]["value"] == 200.0
    assert valuation.peers("GOOG") == valuation.peers("GOOGL")
    assert valuation.peer_set("GOOG") == valuation.peer_set("GOOGL")


def _tracker(*positions: dict[str, Any]) -> Any:
    def get(path: str) -> dict[str, Any]:
        if path != "/api/v1/portfolio/positions":
            raise roster.TrackerError("not served")
        return {"snapshot_date": DAY, "positions": list(positions)}

    return get


def _position(ticker: str, pct: float, **more: Any) -> dict[str, Any]:
    return {"ticker": ticker, "percent_of_portfolio": pct, "option_contract": None} | more


def test_book_weights_merge_share_classes_and_drop_option_symbols(store: KernelStore) -> None:
    today = dt.date.fromisoformat(DAY)
    earlier = _series("weight:GOOG", "BOOK", "weight", 0.05)  # stored today, before the merge
    store.add_series([earlier])
    assert set(portfolio.book(store)["weights"]) == {"GOOGL"}
    get = _tracker(
        _position("GOOG", 5.0), _position("GOOGL", 3.0), _position("ACME", 4.0),
        _position(OPTION, 9.0),
    )  # fmt: skip
    for _ in range(2):  # a second pass of the day changes nothing
        assert portfolio.sync(store, today=today, get=get)["names"] == 2
        weights = {t: r["value"] for t, r in portfolio.book(store)["weights"].items()}
        assert weights == pytest.approx({"ACME": 0.04, "GOOGL": 0.08})
        assert audit.weight_snapshots(store, DAY) == [(DAY, pytest.approx(weights))]


@pytest.mark.usefixtures("semiannual_issuer")
def test_only_a_stated_semi_annual_reporter_reports_in_halves() -> None:
    assert (issuers.cadence("9999.HK"), issuers.period_months("9999.HK")) == ("semiannual", 6)
    assert (issuers.cadence("ACME"), issuers.period_months("ACME")) == ("quarterly", 3)
    kinds = ("Q2", "6M", "H2", "9M", "FY", None)
    assert [k for k in kinds if issuers.single_period("9999.HK", k)] == ["Q2", "6M", "H2"]
    assert [k for k in kinds if issuers.single_period("ACME", k)] == ["Q2"]


def test_the_tax_ladder_and_look_through_follow_the_book(store: KernelStore) -> None:
    held = _position(
        "GOOG", 5.0, market_value=1000.0,
        accounts=[{"account_id": 1, "quantity": 10, "market_value": 1000.0, "cost_basis": 500.0}],
    )  # fmt: skip
    fills = [{"ticker": "GOOG", "type": "buy", "date": "2024-01-02", "quantity": 10, "price": 50,
              "account_id": 1}]  # fmt: skip
    option = held | {"ticker": OPTION}
    ladder = risk.tax_ladder(
        {"positions": [held, option]}, fills, today=dt.date.fromisoformat(DAY), root=None
    )
    (item,) = ladder["tiers"]["low_friction"]
    assert item["ticker"] == "GOOGL" and item["tax_status"] == "verified"  # its own fills matched
    store.add_series(
        [
            _series("weight:GOOGL", "BOOK", "weight", 0.05),
            _series("holding:FUND:GOOG", "FUND", "weight", 0.02)
            | {"detail_json": json.dumps({"constituent_ticker": "GOOG"})},
        ]
    )
    assert [s["ticker"] for s in etf.overlap(store, "FUND")["shared"]] == ["GOOGL"]


def test_ir_docs_reads_either_share_class_as_the_kernel_ticker(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    def feed(host: str, *_args: object) -> list[str]:
        asked.append(host)
        return ["https://cdn.example.com/q3.pdf"]

    def refused(url: str, _timeout: float) -> bytes:
        return b"<html>Access Denied</html>"

    monkeypatch.setattr(transcripts, "feed_links", feed)
    store.begin()
    acquire.store_bytes(
        store, ticker="GOOGL", source="sec_edgar", kind=acquire.EARNINGS_KIND,
        url="https://www.sec.gov/synthetic.htm", filed_at="2026-10-29T20:00:00+00:00",
        content=b"synthetic release", period_end="2026-09-30",
    )  # fmt: skip
    store.commit()
    (listed,) = ir_docs.missing(store, ["GOOG", "GOOGL"], since="2026-07-01")  # one name, once
    assert (listed["ticker"], listed["quarters"]) == ("GOOGL", ["Q3 2026"])
    assert listed["pages"] == [
        f"https://www.google.com/finance/quote/{name}:NASDAQ/earnings" for name in ("GOOGL", "GOOG")
    ]
    (synced,) = ir_docs.sync(store, "GOOG", since="2026-07-01", fetch_bytes=refused)
    assert (synced.ticker, synced.reason, asked) == ("GOOGL", "not_a_pdf", ["abc.xyz"])
    look = {"ticker": "goog", "quarter": "Q3 2026", "url": None}
    (added,) = ir_docs.add(store, [look], since="2026-07-01")
    assert (added.ticker, added.status) == ("GOOGL", ir_docs.NOT_LISTED)
    assert ir_docs.missing(store, ["GOOG"], since="2026-07-01") == []
    (blank,) = ir_docs.add(store, [look | {"ticker": ""}], since="2026-07-01")
    assert (blank.ticker, blank.reason) == ("", "unknown_ticker")


# --- option symbols --------------------------------------------------------------------------


def test_an_option_symbol_never_becomes_an_issuer(store: KernelStore) -> None:
    with pytest.raises(ValueError, match="option contract"):
        store.ensure_issuer(OPTION)
    with pytest.raises(ValueError, match="option contract"):
        roster.change(store, "evaluation", OPTION, add=True)
    with pytest.raises(ValueError, match="option contract"):
        journal.add(store, body="A limit.", ticker=OPTION)
    with pytest.raises(ValueError, match="option contract"):
        decisions.record(store, ticker=OPTION, action="buy", note="x", allow_thin=True)
    assert not store.in_transaction and store.issuer_id(OPTION) is None
    fill = {"ticker": OPTION, "type": "buy", "date": DAY, "amount": 5000}
    assert decisions.from_fills(store, [fill])["skipped"] == 1


def test_a_listed_option_symbol_can_be_removed(store: KernelStore) -> None:
    store.begin()
    leaked = store.insert_one("issuers", {"ticker": OPTION})
    store.insert_one(
        "owner_lists", {"issuer_id": leaked, "list": "watchlist", "added_at": DAY, "author": "x"}
    )
    store.commit()
    assert roster.change(store, "watchlist", OPTION, add=False)
    assert roster.owner_list(store, "watchlist") == []


def test_held_stocks_drops_an_unmarked_option_and_a_leak_leaves_the_portfolio(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = {1: "GOOG", 2: OPTION, 3: "ACME"}
    securities = {
        "securities": [
            {"security_id": i, "ticker": t, "asset_type": "Stock", "name": f"{t} Inc"}
            for i, t in names.items()
        ]
    }
    positions = {
        "positions": [{"security_id": i, "ticker": t, "quantity": 1} for i, t in names.items()]
    }
    assert roster.held_stocks(positions, securities) == ["ACME", "GOOGL"]
    store.begin()
    store.insert_one("issuers", {"ticker": OPTION, "list_type": "portfolio"})
    store.commit()
    payloads: dict[str, dict[str, Any]] = {
        "/api/v1/portfolio/positions": positions,
        "/api/v1/securities": securities,
        "/api/v1/accounts": {"meta": {"is_partial": True}},  # a lagging account defers removals
    }

    def fetch(base: str, path: str) -> dict[str, Any]:
        return payloads[path]

    monkeypatch.setattr(roster, "fetch", fetch)
    done = roster.sync_portfolio(store, "http://127.0.0.1:1")
    assert done["removed"] == [OPTION] and done["removal_deferred"] == []
    assert store.portfolio_tickers() == ["ACME", "GOOGL"]


# --- the issuer's name -----------------------------------------------------------------------


def _name(store: KernelStore, ticker: str) -> str | None:
    issuer_id = store.issuer_id(ticker)
    row = store.conn.execute("SELECT name FROM issuers WHERE id = ?", (issuer_id,)).fetchone()
    return row["name"]


def test_a_name_fills_a_blank_and_only_sec_replaces_one(store: KernelStore) -> None:
    acme = store.ensure_issuer("ACME")
    store.commit()
    assert not store.set_issuer_name(acme, "  ") and _name(store, "ACME") is None
    assert store.set_issuer_name(acme, " Acme Widgets ") and _name(store, "ACME") == "Acme Widgets"
    assert not store.set_issuer_name(acme, "Acme (Yahoo)")
    assert store.set_issuer_name(acme, "ACME WIDGETS INC", overwrite=True)
    assert not store.set_issuer_name(acme, "ACME WIDGETS INC", overwrite=True)  # unchanged
    assert not store.set_issuer_name(999, "Nobody")
    assert _name(store, "ACME") == "ACME WIDGETS INC" and not store.in_transaction


class _Publisher:
    def quote(self, ticker: str) -> dict[str, Any]:
        return {"price": 10.0, "currency": "USD", "name": f"{ticker} from Yahoo"}

    def history(self, ticker: str, start: str) -> list[tuple[str, float]]:
        return []

    def bars(self, ticker: str, start: str) -> list[market.Bar]:
        return []

    def estimates(self, ticker: str) -> dict[str, list[dict[str, Any]]]:
        return {}


def test_names_come_from_yahoo_then_sec(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    today = dt.date.fromisoformat(DAY)
    store.ensure_issuer("GOOGL")
    store.commit()
    assert market.sync(store, "GOOG", _Publisher(), today=today).ticker == "GOOGL"
    assert store.series("price:GOOGL") and not store.series("price:GOOG")
    assert _name(store, "GOOGL") == "GOOGL from Yahoo" and not store.in_transaction
    market.sync(store, "PEER", _Publisher(), today=today, peer=True)
    assert store.issuer_id("PEER") is None  # a price never makes an issuer

    def index(cik: str) -> object:
        return {"name": "Synthetic Search Inc.", "filings": {"recent": {}}}

    monkeypatch.setattr(acquire, "submissions_index", index)
    acquire.sec_reports(store, ticker="GOOG", today=today, cik="1")
    store.commit()
    market.sync(store, "GOOGL", _Publisher(), today=today)
    assert _name(store, "GOOGL") == "Synthetic Search Inc."  # SEC's name stands


def test_the_tracker_names_held_issuers(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    payloads: dict[str, dict[str, Any]] = {
        "/api/v1/portfolio/positions": {
            "positions": [{"security_id": 1, "ticker": "ACME", "quantity": 1}]
        },
        "/api/v1/securities": {
            "securities": [
                {"security_id": 1, "ticker": "ACME", "asset_type": "Stock", "name": "Acme Widgets"},
                {"security_id": 2, "ticker": "SOLD", "asset_type": "Stock", "name": "Sold Co"},
            ]
        },
        "/api/v1/accounts": {"meta": {}},
    }

    def fetch(base: str, path: str) -> dict[str, Any]:
        return payloads[path]

    monkeypatch.setattr(roster, "fetch", fetch)
    assert roster.sync_portfolio(store, "http://127.0.0.1:1")["status"] == "ok"
    assert _name(store, "ACME") == "Acme Widgets" and store.issuer_id("SOLD") is None


@pytest.mark.usefixtures("semiannual_issuer")
def test_occ_dotted_adjusted_multi_alias_cadence_non_sec_and_etf_guard(store: KernelStore) -> None:
    """M-62..M-66: dotted/adjusted OCC options, multi-alias & ADR ratios, per-metric cadence,
    manual non-SEC skip, verified US exchanges, and ETF bare foreign collision guard."""
    # M-66: dotted & adjusted OCC option symbols
    assert issuers.is_option_symbol("BRK.B270115C00500000")
    assert issuers.is_option_symbol("NVO1270319C00055000")
    assert not issuers.is_option_symbol("BRK.B")

    # M-65: multi-alias & verified ADR ratios
    assert issuers.kernel_ticker("2330.TW") == "TSM"
    assert issuers.kernel_ticker("MC.PA") == "LVMUY"
    assert issuers.kernel_ticker("7974.T") == "NTDOY"
    assert issuers.adr_ratio("LVMUY") == pytest.approx(0.2)
    assert issuers.adr_ratio("NTDOY") == pytest.approx(0.25)

    # M-64: verified US exchanges; no direct issuer feed, and sync never guesses a Google URL
    assert issuers.exchange("AVGO") == "NASDAQ"
    assert issuers.exchange("ORCL") == "NYSE"
    assert ir_docs.sync(store, "9999.HK", since="2026-01-01") == []

    # M-62: LVMUY per-metric cadence (revenue quarterly, operating/net income semiannual)
    assert issuers.cadence("LVMUY", "fin:revenue") == "quarterly"
    assert issuers.cadence("LVMUY", "fin:operating_income") == "semiannual"
    assert issuers.single_period("LVMUY", "6M", "fin:operating_income") is True
    assert issuers.single_period("LVMUY", "6M", "fin:revenue") is False

    # M-63: non-SEC manual issuer skips EDGAR cleanly
    res = acquire.sec_filings(store, ticker="9999.HK", since="2026-01-01")
    assert len(res) == 1 and res[0].status == "skipped" and res[0].reason == "manual_non_sec_issuer"
    cf = acquire.sec_sync(store, ticker="9999.HK", period_end="2026-06-30")
    assert cf.status == "skipped" and cf.reason == "non_sec_issuer"

    # M-65: ETF overlap skips bare non-US symbol colliding with US holding (e.g. UK PRU vs US ORCL)
    store.begin()
    store.ensure_issuer("ORCL")
    store.add_series(
        [
            _series("weight:ORCL", "ORCL", "weight", 0.05),
            _series("holding:EFA:ORCL", "EFA", "weight", 0.02)
            | {
                "detail_json": json.dumps(
                    {"constituent_ticker": "ORCL", "country": "United Kingdom"}
                )
            },
        ]
    )
    store.commit()
    ov = etf.overlap(store, "EFA")
    assert ov["shared"] == []
