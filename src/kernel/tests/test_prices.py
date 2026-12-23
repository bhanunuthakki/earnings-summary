"""K8 parity gaps: dividends and adjusted closes (schema v6), the style-drift loadings and eval,
insider lines in the executive-pay evidence, and tenets in portfolio Ask. Synthetic data, fake
publishers and fake writers: no network, no LLM."""

from __future__ import annotations

import datetime as dt
import json
import math
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from kernel import __main__ as cli
from kernel import acquire, ask, extract, insiders, lenses, market, risk, style, tenets
from kernel.store import KernelStore

TODAY = dt.date(2026, 11, 29)
ON = "2026-11-27"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    yield kernel
    kernel.close()


def _trading_days(start: str, n: int) -> list[str]:
    out: list[str] = []
    day = dt.date.fromisoformat(start)
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day.isoformat())
        day += dt.timedelta(days=1)
    return out


class Publisher:
    """Bars for any ticker; ``dividends`` maps a day to its cash dividend. Adjusted closes
    follow the publisher's rule, so the stored ``adj_close`` is what Yahoo would give."""

    def __init__(self, closes: dict[str, dict[str, float]], dividends: dict[str, float]) -> None:
        self.closes, self.dividends, self.calls = closes, dividends, []

    def quote(self, ticker: str) -> dict[str, Any]:
        return {"currency": "USD"}

    def estimates(self, ticker: str) -> dict[str, list[dict[str, Any]]]:
        return {}

    def history(self, ticker: str, start: str) -> list[tuple[str, float]]:
        return [(b.day, b.close) for b in self.bars(ticker, start)]

    def bars(self, ticker: str, start: str) -> list[market.Bar]:
        self.calls.append((ticker, start))
        days = sorted(self.closes.get(ticker, {}))
        closes = self.closes.get(ticker, {})
        factor, adj = 1.0, {}
        for i in range(len(days) - 1, -1, -1):
            adj[days[i]] = closes[days[i]] * factor
            if i and self.dividends.get(days[i]):
                factor *= 1 - self.dividends[days[i]] / closes[days[i - 1]]
        return [
            market.Bar(d, closes[d], self.dividends.get(d, 0.0), adj[d]) for d in days if d >= start
        ]


def _weights(store: KernelStore, weights: dict[str, float], day: str = ON) -> None:
    store.add_series(
        [
            {
                "series_key": f"weight:{t}",
                "ticker": "BOOK",
                "kind": "weight",
                "observed_on": day,
                "value": w,
                "unit": "weight",
                "publisher": "test",
                "captured_at": f"{day}T00:00:00+00:00",
            }
            for t, w in weights.items()
        ]
    )


# --------------------------------------------------------------------------- dividends


def test_adjusted_closes_follow_the_publisher_rule_and_multiples_stay_plain(
    store: KernelStore,
) -> None:
    days = _trading_days("2026-11-02", 6)
    closes = {"ACME": dict(zip(days, [100.0, 101.0, 102.0, 99.0, 100.0, 103.0], strict=True))}
    source = Publisher(closes, {days[3]: 2.0})  # 2.00 goes ex on the fourth day
    store.begin()
    rows = market.bar_rows(
        store, "ACME", source.bars("ACME", days[0]), currency="USD", captured="c1"
    )
    store.add_series(rows)
    store.commit()
    stored = store.series("price:ACME")
    assert [r["dividend"] for r in stored] == [0.0, 0.0, 0.0, 2.0, 0.0, 0.0]
    got = dict(market.adjusted(store, "ACME", ON))
    for r in stored:  # the derived series equals the publisher's adjusted close
        assert got[r["observed_on"]] == pytest.approx(r["adj_close"], rel=1e-12)
    # the ex-day move is the total return 99 / (102 - 2), not the plain 99 / 102
    assert got[days[3]] / got[days[2]] == pytest.approx(99.0 / (102.0 - 2.0), rel=1e-12)
    assert risk.closes(store, "ACME", ON) == market.adjusted(store, "ACME", ON)
    read: list[str] = []
    store.conn.set_trace_callback(read.append)
    with market.one_history():  # one page: one read, and no caller can change another's copy
        market.adjusted(store, "ACME", ON).clear()
        assert dict(market.adjusted(store, "ACME", ON)) == got and len(read) == 1
    market.adjusted(store, "ACME", ON)
    assert len(read) == 2  # nothing is held after the page
    store.conn.set_trace_callback(None)
    # multiples and DCF read the plain close
    assert store.series("price:ACME", end=ON, latest_only=True)[0]["value"] == 103.0


def test_sync_backfills_pre_v6_rows_and_stores_a_dividend_once(store: KernelStore) -> None:
    days = _trading_days("2026-06-01", 30)
    closes = {"ACME": {d: 100.0 + i for i, d in enumerate(days)}}
    store.add_series(  # closes stored before schema v6: no dividend, no adjusted close
        [
            {
                "series_key": "price:ACME",
                "ticker": "ACME",
                "kind": "price",
                "observed_on": d,
                "value": c,
                "unit": "per_share",
                "publisher": market.PUBLISHER,
                "captured_at": "2026-07-01T00:00:00+00:00",
            }
            for d, c in closes["ACME"].items()
        ]
    )
    source = Publisher(closes, {days[10]: 1.5})
    got = market.sync(store, "ACME", source, today=dt.date(2026, 7, 13))
    assert got.status == "ok" and source.calls[-1][1] < days[0]  # fetched the whole window
    assert all(r["dividend"] is not None for r in store.series("price:ACME"))
    assert store.series("price:ACME", start=days[10], end=days[10])[0]["dividend"] == 1.5
    before = len(store.conn.execute("SELECT id FROM series").fetchall())
    market.sync(store, "ACME", source, today=dt.date(2026, 7, 13))
    after = len(store.conn.execute("SELECT id FROM series").fetchall())
    assert source.calls[-1][1] == days[-1] and after == before  # nothing new to store


def test_a_split_refetches_the_window(store: KernelStore) -> None:
    days = _trading_days("2026-06-01", 10)

    class Splitter(Publisher):
        def __init__(self) -> None:
            super().__init__({"ACME": {d: 200.0 for d in days[:8]}}, {})
            self.split = False

        def bars(self, ticker: str, start: str) -> list[market.Bar]:
            self.calls.append((ticker, start))
            if not self.split:
                return [market.Bar(d, 200.0) for d in days[:8] if d >= start]
            # after a 2-for-1 on day 9 the publisher re-bases every earlier close
            return [
                market.Bar(d, 100.0, split=2.0 if d == days[8] else 0.0) for d in days if d >= start
            ]

    source = Splitter()
    market.sync(store, "ACME", source, today=dt.date(2026, 6, 10))
    source.split = True
    market.sync(store, "ACME", source, today=dt.date(2026, 6, 15))
    assert source.calls[-1][1] < days[0]  # the split forced a fetch of the whole window
    assert {r["value"] for r in store.series("price:ACME")} == {100.0}
    assert json.loads(store.series("price:ACME", start=days[8])[0]["detail_json"]) == {"split": 2.0}


def test_an_intraday_quote_between_closes_is_not_a_return_day(store: KernelStore) -> None:
    days = _trading_days("2026-11-23", 3)
    source = Publisher({"ACME": dict(zip(days, [10.0, 11.0, 12.0], strict=True))}, {})
    store.add_series(
        market.bar_rows(store, "ACME", source.bars("ACME", days[0]), currency=None, captured="c")
    )
    quote = {
        "series_key": "price:ACME",
        "ticker": "ACME",
        "kind": "price",
        "value": 11.5,
        "unit": "per_share",
        "publisher": market.PUBLISHER,
        "captured_at": "q",
    }
    store.add_series([quote | {"observed_on": "2026-11-22"}, quote | {"observed_on": "2026-11-28"}])
    got = [d for d, _ in market.adjusted(store, "ACME", "2026-11-30")]
    assert got == [*days, "2026-11-28"]  # a Sunday quote is dropped; today's quote is kept


def test_risk_share_on_adjusted_closes_ignores_a_dividend_drop(store: KernelStore) -> None:
    rng = np.random.default_rng(3)
    days = _trading_days("2025-06-02", 200)
    paths: dict[str, dict[str, float]] = {}
    for t in ("AAA", "BBB"):
        level = 100.0
        paths[t] = {}
        for d in days:
            level *= math.exp(float(rng.normal(0, 0.01)))
            paths[t][d] = level
    plain = {d: c for d, c in paths["AAA"].items()}
    ex = days[120]
    for d in days[120:]:  # the plain close falls by the 5.00 dividend on the ex day
        plain[d] = paths["AAA"][d] - 5.0 * paths["AAA"][d] / paths["AAA"][days[119]]
    source = Publisher({"AAA": plain, "BBB": paths["BBB"]}, {ex: 5.0})
    for t in ("AAA", "BBB"):
        store.add_series(
            market.bar_rows(store, t, source.bars(t, days[0]), currency=None, captured="c")
        )
    _weights(store, {"AAA": 0.5, "BBB": 0.5}, days[-1])
    got = risk.risk_share(store, {"AAA": 0.5, "BBB": 0.5}, days[-1])
    returns = {
        t: np.diff(np.log([c for _, c in market.adjusted(store, t, days[-1])]))
        for t in ("AAA", "BBB")
    }
    assert abs(returns["AAA"][119]) < 0.05  # no 5% drop on the ex day
    assert got["available"] and got["observations"] == 199


# --------------------------------------------------------------------------- style drift


def test_style_eval_cases_pass_through_the_single_path() -> None:
    result = style.run_cases()
    assert result["cases"] == 10 and result["passed"] == 10, result["results"]
    assert style.RUBRIC.is_file() and "Pass threshold: 0.82" in style.RUBRIC.read_text()


def test_book_style_loadings_are_stored_cited_and_reused(store: KernelStore) -> None:
    days = _trading_days("2025-01-06", 260)
    base = [0.01 * math.sin(i * 0.7) + 0.002 * math.cos(i * 1.3) for i in range(len(days))]

    def path(rets: list[float]) -> dict[str, float]:
        level, out = 100.0, dict[str, float]()
        for d, r in zip(days, rets, strict=True):
            level *= math.exp(r)
            out[d] = level
        return out

    flat = [0.001] * len(days)
    closes = {
        "SPY": path(flat),
        "VUG": path([0.002] * len(days)),
        "VTV": path([0.002 + b for b in base]),
        "IWM": path([0.001 + 2 * b for b in base]),
        "MTUM": path([0.001 - b for b in base]),
        "AAA": path(base),
    }
    source = Publisher(closes, {})
    for t in closes:
        store.add_series(
            market.bar_rows(store, t, source.bars(t, days[0]), currency=None, captured="c")
        )
    on = days[-1]
    _weights(store, {"AAA": 0.6, "SPY": 0.3, "SGOV": 0.1}, on)  # SPY and cash are not style bets
    got = style.book(store, on)
    legs = {leg["key"]: leg for leg in got["legs"]}
    assert legs["value"]["book_beta"] == pytest.approx(1.0, abs=1e-6)
    assert legs["size"]["book_beta"] == pytest.approx(0.5, abs=1e-6)
    assert legs["momentum"]["book_beta"] == pytest.approx(-1.0, abs=1e-6)
    assert [x["ticker"] for x in legs["value"]["top"]] == ["AAA"]
    sid = int(legs["value"]["cite"][3:-1])
    assert store.series_by_id([sid])[0]["series_key"] == "book:style_value"
    assert style.book(store, on)["legs"][0]["cite"] == legs["value"]["cite"]  # unchanged: reused
    bundle, _, _ = lenses.book_evidence(store, dt.date.fromisoformat(on))
    assert bundle["style_loadings"]["available"] and "style_value" in bundle["posture"]


def test_grade_reads_the_rubric_and_records_a_run(store: KernelStore) -> None:
    assert style.grade(store, lambda p: "")["status"] == "no_attack"
    found = lenses.items(
        "## style_drift: Momentum beyond the sleeve\nSeverity: med\nAttack: The book leans on "
        "momentum.\nQuestion: Is that intended?\nProposed change: Cap the momentum sleeve.\n"
    )
    lenses.record_items(store, None, found, None, "2026-11", {"style_drift": {"style": {"x": 1}}})
    store.commit()
    seen: list[str] = []

    def judge(prompt: str) -> str:
        seen.append(prompt)
        scores = dict.fromkeys(("source_fidelity", "reasoning_quality", "countercase"), 1.0)
        return json.dumps({"scores": scores | {"calibration": 0.5}, "rationale": "ok"})

    got = style.grade(store, judge)
    assert got["status"] == "graded" and got["score"] == pytest.approx(0.875) and got["passed"]
    assert "# Rubric: red_team_cross_book" in seen[0] and '"x": 1' in seen[0]
    assert store.runs("style_drift_grade")


def test_kernel_eval_style_runs_without_a_model(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "k.db"
    KernelStore.create(db).close()
    assert cli.main(["eval", "style", "--db", str(db)]) == 0
    assert json.loads(capsys.readouterr().out)["cases"]["passed"] == 10


# --------------------------------------------------------------------------- insiders, tenets


FORM4 = b"""<?xml version="1.0"?>
<ownershipDocument>
  <issuer><issuerCik>0000000001</issuerCik></issuer>
  <reportingOwner>
    <reportingOwnerId><rptOwnerName>Roe Jane</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship><isOfficer>1</isOfficer>
      <officerTitle>Chief Executive Officer</officerTitle></reportingOwnerRelationship>
  </reportingOwner>
  <aff10b5One>0</aff10b5One>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <securityTitle><value>Common Stock</value></securityTitle>
      <transactionDate><value>2026-11-02</value></transactionDate>
      <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
      <transactionAmounts><transactionShares><value>1000</value></transactionShares>
        <transactionPricePerShare><value>12.5</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
      <postTransactionAmounts><sharesOwnedFollowingTransaction><value>5000</value>
      </sharesOwnedFollowingTransaction></postTransactionAmounts>
    </nonDerivativeTransaction>
    <nonDerivativeTransaction>
      <securityTitle><value>Common Stock</value></securityTitle>
      <transactionDate><value>2026-11-02</value></transactionDate>
      <transactionCoding><transactionCode>A</transactionCode></transactionCoding>
      <transactionAmounts><transactionShares><value>300</value></transactionShares>
        <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
</ownershipDocument>"""


def test_exec_pay_evidence_carries_ranked_insider_lines(store: KernelStore) -> None:
    store.begin()
    for kind, url, body in (
        (acquire.PROXY_KIND, "https://www.sec.gov/acme/def14a.htm", b"<p>Bonus on revenue.</p>"),
        (extract.FORM4_KIND, "https://www.sec.gov/acme/form4.xml", FORM4),
    ):
        got = acquire.store_bytes(
            store, ticker="ACME", source="sec_edgar", kind=kind, url=url, content=body,
            period_end="2026-11-02",
        )  # fmt: skip
        assert got.document_id is not None
        extract.document(store, got.document_id)
    store.commit()
    ranked = insiders.signals(store, "ACME", today=TODAY)
    assert [r["type"] for r in ranked] == ["buy"]  # the grant is noise (legacy)
    # legacy conviction: CEO floor 1.0 x buy 1.0 x log10(12,500)/8, cluster bonus 0.05
    assert ranked[0]["signal_strength"] == pytest.approx(math.log10(12_500) / 8 + 0.05, abs=1e-4)
    bundle = lenses.evidence(store, "exec_pay", "ACME", TODAY)
    seen = bundle["insider_activity"]
    assert seen["form4_filings_on_file"] == 1 and seen["open_market_buys"] == 1
    assert seen["ranked"][0]["cite"].startswith("[p:") and seen["note"] is None
    assert "Roe Jane (Chief Executive Officer) bought" in seen["signals"][0]


def test_portfolio_ask_sees_current_tenets_as_priors(store: KernelStore) -> None:
    _weights(store, {"ACME": 0.2})
    tenets.add(store, "Size up only after two confirming prints.")
    old = tenets.add(store, "Never average down.", "tenet:average-down")
    tenets.add(store, "Average down only with an intact case.", "tenet:average-down")
    seen: list[str] = []

    def writer(prompt: str) -> str:
        seen.append(prompt)
        return "Not in the evidence: the question needs prices."

    ask.ask(store, ask.PORTFOLIO, "Should I add?", writer, today=TODAY)
    evidence = json.loads(seen[0].split("<evidence>\n", 1)[1].split("\n</evidence>", 1)[0])
    shown = [t["tenet"] for t in evidence["tenets"]]
    assert shown == [
        "Size up only after two confirming prints.",
        "Average down only with an intact case.",
    ]
    assert old not in {t["id"] for t in evidence["tenets"]}
    assert "soft priors" in seen[0]
