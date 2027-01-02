"""The DCF balance-sheet bridge, the stock compensation basis, the fiscal year of a consensus
estimate, the split basis of a share count and the sign of the DCF upside: each amount counted
once, on one basis, for the year it belongs to. Synthetic data."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kernel import (
    artifacts,
    dcf,
    dcf_assume,
    extract,
    facts,
    llm,
    loop,
    market,
    reader,
    sweep,
    valuation,
)
from kernel.store import KernelStore
from kernel.tests.dcf_synthetic import FCFF
from kernel.tests.test_dcf_edges import assumption_answer, assumption_record
from kernel.tests.test_k7 import seedable, series_row

CASH, INVESTMENTS = "fin:cash_and_equivalents", "fin:short_term_investments"
COMBINED = "fin:cash_and_short_term_investments"
LONG, SHORT = "fin:long_term_debt", "fin:short_term_debt"
CURRENT_LONG = "fin:long_term_debt_current_excluding_leases"
Q3 = "2026-09-30"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    kernel.commit()
    yield kernel
    kernel.close()


def _sheet(
    store: KernelStore,
    values: dict[str, float],
    end: str = Q3,
    kind: str = "Q3",
    label: str | None = None,
) -> None:
    """Balance-sheet facts of one date, in millions."""
    store.begin()
    store.ensure_metrics([{"key": k, "family": "financial", "label": k[4:]} for k in values])
    store.insert_rows(
        "facts",
        [
            {
                "issuer_id": 1,
                "metric_key": key,
                "period_end": end,
                "period_type": kind,
                "dims_json": "{}",
                "value": value * 1e6,
                "unit": "USD",
                "raw_label": label if key == LONG else None,
                "kind": "reported",
                "document_id": 1,
                "status": "admitted",
            }
            for key, value in values.items()
        ],
    )
    store.commit()


def _seeded(store: KernelStore) -> tuple[dict[str, Any], dict[str, Any]]:
    inputs, meta = dcf.seed(store, "ACME", on="2026-11-20")
    return inputs, meta["source"]


# --- the balance-sheet bridge ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("values", "cash"),
    [
        ({CASH: 1_000, INVESTMENTS: 4_000}, 5_000),
        ({CASH: 1_000, INVESTMENTS: 4_000, COMBINED: 5_000}, 5_000),  # never counted twice
        ({CASH: 1_000, COMBINED: 5_000}, 5_000),  # the combined line holds the missing part
        ({COMBINED: 5_000}, 5_000),
        ({CASH: 1_000}, 1_000),
    ],
)
def test_cash_counts_short_term_investments_once(
    store: KernelStore, values: dict[str, float], cash: float
) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    _sheet(store, values)
    inputs, source = _seeded(store)
    assert inputs["cash_m"] == cash and source["balance_as_of"] == Q3


@pytest.mark.parametrize(
    ("values", "label", "debt"),
    [
        ({"fin:total_debt": 3_500, LONG: 3_000, SHORT: 700}, None, 3_500),
        ({LONG: 3_000, SHORT: 700, CURRENT_LONG: 500}, None, 3_700),
        ({LONG: 3_000, CURRENT_LONG: 500}, "us-gaap:LongTermDebtNoncurrent", 3_500),
        # us-gaap:LongTermDebt already includes the current part
        ({LONG: 3_000, CURRENT_LONG: 500}, "us-gaap:LongTermDebt", 3_000),
        ({LONG: 3_000, SHORT: 700, CURRENT_LONG: 500}, "us-gaap:LongTermDebt", 3_200),
        ({CURRENT_LONG: 500}, None, 500),
    ],
)
def test_debt_takes_the_total_or_parts_that_do_not_overlap(
    store: KernelStore, values: dict[str, float], label: str | None, debt: float
) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    _sheet(store, values, label=label)
    assert _seeded(store)[0]["total_debt_m"] == debt


def test_a_year_end_on_file_as_q4_and_fy_is_counted_once(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)  # FY2025: cash 2,000 and long-term debt 3,000
    _sheet(store, {CASH: 2_001, LONG: 3_001, INVESTMENTS: 500}, "2025-12-31", "Q4")
    inputs, source = _seeded(store)
    assert (inputs["cash_m"], inputs["total_debt_m"]) == (2_501, 3_001)  # the quarter's rows
    quarter = facts.get(store, "ACME", [LONG]).one(LONG, "2025-12-31", "Q4")
    assert quarter is not None and source["from_facts"]["total_debt_m"] == quarter.cite


def test_a_rebuild_takes_the_whole_bridge_and_names_missing_investments(
    store: KernelStore,
) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    dcf.new(store, "ACME", on="2026-11-20")
    _sheet(store, {CASH: 1_000, INVESTMENTS: 4_000, LONG: 2_500, CURRENT_LONG: 250}, "2026-06-30")
    seen = dcf.rebuild(store, "ACME", on="2026-11-21", preview=True)
    assert isinstance(seen, dict)
    assert (seen["inputs"]["cash_m"], seen["inputs"]["total_debt_m"]) == (5_000, 2_750)
    assert len(seen["source"]["refreshed"]["cash_m"].split()) == 2
    assert seen["source"]["not_refreshed"] == []
    _sheet(store, {CASH: 1_100, LONG: 2_500})  # the next quarter has no investments line
    seen = dcf.rebuild(store, "ACME", on="2026-11-21", preview=True)
    assert isinstance(seen, dict) and seen["inputs"]["cash_m"] == 1_100
    (note,) = seen["source"]["not_refreshed"]
    assert "no short-term investments are on file for 2026-09-30" in note and "2026-06-30" in note


def test_the_combined_cash_tag_is_its_own_line() -> None:
    entry = {"end": Q3, "val": 9, "form": "10-Q", "filed": "2026-10-30", "accn": "1", "fp": "Q3"}
    tags = ("CashAndCashEquivalentsAtCarryingValue", "CashCashEquivalentsAndShortTermInvestments")
    payload = {"facts": {"us-gaap": {tag: {"units": {"USD": [entry]}} for tag in tags}}}
    rows = extract.companyfacts_rows(
        payload, issuer_id=1, document_id=1, captured_at="2026-11-01", stated_fye_month=12
    )
    assert [r["metric_key"] for r in rows] == [CASH, COMBINED]


# --- stock compensation ----------------------------------------------------------------------


def test_the_terminal_ebit_multiple_applies_after_stock_compensation() -> None:
    def terminal(basis: str, **over: float) -> tuple[float, dict[str, Any]]:
        out = dcf.fcff({**FCFF, "terminal_basis": basis, **over})
        pv = sum(r["fcf"] / (1 + out["wacc"]) ** r["year"] for r in out["rows"])
        value = (out["operating_value_m"] - pv) * (1 + out["wacc"]) ** 10 / FCFF["exit_multiple"]
        return value, out["rows"][-1]

    ebit, last = terminal("EV/EBIT")
    charge = FCFF["terminal_sbc_pct"] * last["revenue"]
    assert ebit == pytest.approx(last["ebit"] - charge)
    assert terminal("EV/EBITDA")[0] == pytest.approx(ebit + last["da"])  # one basis for both
    free, last = terminal("EV/EBIT", terminal_sbc_pct=0.0)
    assert free == pytest.approx(last["ebit"])


def _pass(store: KernelStore, margin: float, anchor: str) -> tuple[dict[str, Any], str]:
    answer = assumption_answer("", near_term_op_margin=margin, narrative="Growth fades.")
    answer["assumption_records"] = [
        assumption_record(r["field"], "", anchor=anchor)
        if r["field"] == "near_term_op_margin"
        else assumption_record(r["field"], "", anchor="Growth fades with size.")
        for r in answer["assumption_records"]
    ]
    seen: list[str] = []

    def fake(prompt: str) -> llm.Completion:
        seen.append(prompt)
        return llm.Completion(text=json.dumps(answer), model="test")

    got = dcf_assume.propose(store, "ACME", on="2026-11-29", complete=fake)
    return got, seen[0]


def _cites(store: KernelStore) -> tuple[str, str, str]:
    """The FY2025 cites of operating income, stock compensation and revenue."""
    keys = (dcf_assume.OPERATING, dcf_assume.SBC, dcf_assume.REVENUE)
    found = facts.get(store, "ACME", keys)
    got = [found.one(k, "2025-12-31", "FY") for k in keys]
    op, sbc, revenue = (f.cite for f in got if f is not None)
    return op, sbc, revenue


def test_the_assumption_prompt_states_the_margin_on_the_model_basis(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)  # GAAP 20%, stock compensation 5%, revenue 12,000
    dcf.save(store, "ACME", "fcff", {**FCFF, "near_sbc_pct": 0.05}, on="2026-11-01", source={})
    store.commit()
    op, sbc, revenue = _cites(store)
    anchor = f"FY2025 operating income {op} plus stock compensation {sbc}, over revenue {revenue}."
    got, prompt = _pass(store, 0.25, anchor)
    assert (
        f"ex-SBC operating margin FY 2025-12-31: 25.0% = (operating income {op} "
        f"+ stock compensation {sbc}) / revenue {revenue}" in prompt
    )
    example = json.loads(prompt[prompt.rindex('{"field"') : prompt.rindex("]}")])
    assert "plus stock compensation [f:ID]" in example["anchor"]
    assert got["record_issues"] == []


@pytest.mark.parametrize(
    ("margin", "cites_sbc", "sbc_pct", "refused"),
    [
        (0.20, True, 0.05, True),  # the GAAP margin itself, whatever the anchor says
        (0.215, False, 0.05, True),  # GAAP anchor and a small step up from it
        (0.25, False, 0.05, False),  # the value already excludes stock compensation
        (0.22, True, 0.05, False),  # a stated view on the right basis
        (0.20, False, 0.005, False),  # stock compensation too small to matter
    ],
)
def test_a_margin_that_charges_stock_compensation_twice_cannot_be_saved(
    store: KernelStore, margin: float, cites_sbc: bool, sbc_pct: float, refused: bool
) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    inputs = {**FCFF, "near_sbc_pct": sbc_pct, "near_op_margin": 0.3}
    dcf.save(store, "ACME", "fcff", inputs, on="2026-11-01", source={})
    store.commit()
    op, sbc, revenue = _cites(store)
    plus = f" plus stock compensation {sbc}" if cites_sbc else ""
    got, _ = _pass(store, margin, f"FY2025 operating income {op}{plus} over revenue {revenue}.")
    assert any("charged twice" in issue for issue in got["record_issues"]) == refused
    if refused:
        with pytest.raises(dcf.DcfError, match="cannot be saved"):
            dcf_assume.save(store, "ACME", got, on="2026-11-29")


def test_a_rebuild_names_a_stock_compensation_rate_or_margin_that_no_longer_fits(
    store: KernelStore,
) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    dcf.new(store, "ACME", on="2026-11-20")
    clean = dcf.rebuild(store, "ACME", on="2026-11-21", preview=True)
    assert isinstance(clean, dict) and clean["source"]["sbc_check"] == []
    changes = {"near_op_margin": "0.2"}
    gaap = dcf.rebuild(store, "ACME", changes, on="2026-11-21", preview=True)
    assert isinstance(gaap, dict)
    (twice,) = gaap["source"]["sbc_check"]
    assert "charged twice" in twice
    assert "Check: near_op_margin 20.0%" in reader.rebuild_page("ACME", gaap)
    stale = dcf.rebuild(store, "ACME", {"near_sbc_pct": "0.02"}, on="2026-11-21", preview=True)
    assert isinstance(stale, dict)
    (rate,) = stale["source"]["sbc_check"]
    assert "kept at 2.0% but the year reports 5.0%" in rate
    assert stale["inputs"]["near_sbc_pct"] == 0.02  # named, never moved without its margin


# --- the fiscal year of a consensus estimate -------------------------------------------------


def _epoch(day: str) -> float:
    return dt.datetime.fromisoformat(f"{day}T00:00:00+00:00").timestamp()


@pytest.mark.parametrize(
    ("next_end", "last_quarter", "last_end", "want"),
    [
        ("2026-11-01", "2026-08-02", "2025-11-02", ("2026-11-01", "2027-11-01")),
        ("2026-11-01", "2026-11-01", "2025-11-02", ("2027-11-01", "2028-11-01")),  # quarter
        ("2026-11-01", None, "2026-11-01", ("2027-11-01", "2028-11-01")),  # year
        ("2025-12-31", "2026-03-31", "2025-12-31", ("2026-12-31", "2027-12-31")),
        ("2026-12-31", "2026-09-30", "2025-12-31", ("2026-12-31", "2027-12-31")),
        ("2027-02-28", None, None, ("2027-02-28", "2028-02-29")),
        ("2026-09-26", "2026-06-27", "2025-09-27", ("2026-09-26", "2027-09-30")),
    ],
)
def test_the_estimate_years_follow_the_last_reported_year(
    next_end: str, last_quarter: str | None, last_end: str | None, want: tuple[str, str]
) -> None:
    epochs = [d and _epoch(d) for d in (next_end, last_quarter, last_end)]
    ends = market.fiscal_year_ends(*epochs)
    assert (ends["0y"], ends["+1y"]) == want


class _Publisher:
    """Yahoo's shape for one company whose year ends on the Sunday nearest October 31."""

    def __init__(self, next_end: str, last_quarter: str, eps: dict[str, dict[str, Any]]) -> None:
        self.next_end, self.last_quarter, self.eps = next_end, last_quarter, eps

    def quote(self, ticker: str) -> dict[str, Any]:
        return {
            "price": 100.0,
            "currency": "USD",
            "fiscal_year_end": _epoch(self.next_end),
            "last_quarter_end": _epoch(self.last_quarter),
        }

    def history(self, ticker: str, start: str) -> list[tuple[str, float]]:
        return []

    def bars(self, ticker: str, start: str) -> list[market.Bar]:
        return []

    def estimates(self, ticker: str) -> dict[str, list[dict[str, Any]]]:
        return {"eps": [{"period": p, "currency": "USD"} | r for p, r in self.eps.items()]}


def _eps(store: KernelStore, on: str) -> dict[str, float]:
    return {k: r["value"] for k, r in market.current_consensus(store, "ACME", "eps", on).items()}


def test_a_stale_next_year_end_does_not_move_each_estimate_back_a_year(
    store: KernelStore,
) -> None:
    before = _Publisher("2026-11-01", "2026-08-02", {"0y": {"avg": 5.0}, "+1y": {"avg": 6.0}})
    market.sync(store, "ACME", before, today=dt.date(2026, 11, 20))
    assert _eps(store, "2026-11-20") == {"2026-11-01": 5.0, "2027-11-01": 6.0}
    after = _Publisher("2026-11-01", "2026-11-01", {"0y": {"avg": 6.1}, "+1y": {"avg": 7.0}})
    market.sync(store, "ACME", after, today=dt.date(2026, 12, 18))
    assert _eps(store, "2026-12-18") == {"2027-11-01": 6.1, "2028-11-01": 7.0}


def test_an_estimate_row_s_own_end_date_decides_its_year(store: KernelStore) -> None:
    eps: dict[str, dict[str, Any]] = {
        "0y": {"avg": 6.0, "endDate": "2027-10-31"},  # the estimates rolled, the dates did not
        "+1y": {"avg": 7.0, "endDate": "2028-10-31"},
        "0q": {"avg": 1.0, "endDate": "2020-01-31"},  # quarters keep prebrief's month ends
    }
    market.sync(
        store, "ACME", _Publisher("2026-11-01", "2026-08-02", eps), today=dt.date(2026, 12, 11)
    )
    assert _eps(store, "2026-12-11") == {"2027-10-31": 6.0, "2028-10-31": 7.0}
    assert store.series("consensus:ACME:eps_q:2026-10-31")  # the quarter after August 2
    same = {"0y": {"avg": 5.0, "endDate": "2026-10-31"}, "+1y": {"avg": 6.0, "endDate": "n/a"}}
    rows = market.consensus_rows(
        "ACME",
        {"eps": [{"period": p} | r for p, r in same.items()]},
        {"0y": "2026-11-01", "+1y": "2027-11-01"},
        "2026-11-20",
        "2026-11-20T00:00:00+00:00",
    )
    assert [r["period_end"] for r in rows] == ["2026-11-01", "2027-11-01"]  # the exact dates stay


class _AfterThePrint(_Publisher):
    """The dates stay on the year that closed on 2026-11-01, with a reported revenue of 106.5bn."""

    def __init__(self, revenue: dict[str, float | str], next_revenue: float) -> None:
        eps = {"0y": {"avg": 11.0, "endDate": "2026-10-31"}, "+1y": {"avg": 17.0}}
        super().__init__("2026-10-31", "2026-08-02", eps)
        self.revenue = [
            {"period": "0y", "currency": "USD", "endDate": "2026-10-31"} | revenue,
            {"period": "+1y", "currency": "USD", "avg": next_revenue, "endDate": "2027-10-31"},
        ]

    def estimates(self, ticker: str) -> dict[str, list[dict[str, Any]]]:
        return super().estimates(ticker) | {"revenue": self.revenue}


def _reported_revenue(store: KernelStore) -> None:
    store.ensure_metrics([{"key": "fin:revenue", "family": "financial", "label": "Revenue"}])
    issuer_id = store.ensure_issuer("ACME")
    for end, value in (("2025-11-02", 63.9e9), ("2026-11-01", 106.5e9)):
        store.insert_one(
            "facts",
            {
                "issuer_id": issuer_id,
                "metric_key": "fin:revenue",
                "period_end": end,
                "period_type": "FY",
                "dims_json": "{}",
                "value": value,
                "unit": "USD",
                "currency": "USD",
                "kind": "reported",
                "status": "admitted",
                "captured_at": "2026-12-11",
            },
        )
    store.commit()


_MOVED = {"2027-10-31": 179.1e9, "2028-10-31": 280.3e9}
_NOT_MOVED = {"2026-10-31": 106.2e9, "2027-10-31": 179.1e9}


@pytest.mark.parametrize(
    ("revenue", "next_revenue", "want"),
    [
        ({"avg": 179.1e9, "yearAgoRevenue": 106.5e9}, 280.3e9, _MOVED),
        ({"avg": 179.1e9}, 280.3e9, _MOVED),
        ({"avg": 106.2e9, "yearAgoRevenue": 63.9e9}, 179.1e9, _NOT_MOVED),
        ({"avg": 106.6e9}, 179.1e9, {}),  # the old estimate, or a flat next year
        ({"avg": 106.5e9, "yearAgoRevenue": 105.5e9}, 179.1e9, {}),  # two flat years
        ({"avg": 179.1e9, "yearAgoRevenue": 106.5e9, "currency": "EUR"}, 280.3e9, {}),
    ],
)
def test_no_reported_year_takes_the_estimate_of_the_next(
    store: KernelStore, revenue: dict[str, float | str], next_revenue: float, want: dict[str, float]
) -> None:
    _reported_revenue(store)
    source = _AfterThePrint(revenue, next_revenue)
    done = market.sync(store, "ACME", source, today=dt.date(2026, 12, 25))
    got = market.current_consensus(store, "ACME", "revenue", "2026-12-25")
    assert {end: row["value"] for end, row in got.items()} == want
    assert list(_eps(store, "2026-12-25")) == list(want)  # both measures are one table
    refused = [r for r in done.reasons if r.endswith(market.CLOSED_YEAR)]
    assert len(refused) == (0 if want else 4)
    assert all(store.series(r.split(":", 1)[1].rpartition(":")[0]) for r in refused)


def test_an_estimate_stored_under_a_reported_year_stops_at_once(store: KernelStore) -> None:
    """The figures of AVGO: 179.1bn was stored for the year to 2026-10-31. The next sync knows it
    is for the next year, so the first row must not serve for the days of the window that remain."""
    revenue: dict[str, float | str] = {"avg": 179.12e9}
    source = _AfterThePrint(revenue, 280.28e9)
    market.sync(store, "ACME", source, today=dt.date(2026, 12, 23))
    wrong = market.current_consensus(store, "ACME", "revenue", "2026-12-23")["2026-10-31"]
    assert wrong["value"] == 179.12e9  # the year is not reported yet
    _reported_revenue(store)
    done = market.sync(store, "ACME", source, today=dt.date(2026, 12, 25))
    for measure in ("revenue", "eps"):
        key = f"consensus:ACME:{measure}:2026-10-31"
        got = market.current_consensus(store, "ACME", measure, "2026-12-25")
        assert list(got) == ["2027-10-31", "2028-10-31"]
        assert f"estimate_retired:{key}:{market.CLOSED_YEAR}" in done.reasons
    now = market.current_consensus(store, "ACME", "revenue", "2026-12-25")
    assert [r["value"] for r in now.values()] == [179.12e9, 280.28e9]
    # The first row stays as what was known on its day; the newer one says what it retires.
    row = store.series("consensus:ACME:revenue:2026-10-31", latest_only=True)[0]
    assert row["value"] is None and json.loads(row["detail_json"])["retires"] == wrong["id"]
    before = market.current_consensus(store, "ACME", "revenue", "2026-12-24")
    assert before["2026-10-31"]["id"] == wrong["id"]
    again = market.sync(store, "ACME", source, today=dt.date(2026, 12, 26))
    assert not [r for r in again.reasons if r.startswith("estimate_retired")]


def test_every_key_of_a_reported_year_is_retired_at_once(store: KernelStore) -> None:
    """A 52-week year can be stored under two dates. To retire only the newer key would give the
    older one back as current."""
    source = _AfterThePrint({"avg": 179.12e9}, 280.28e9)
    market.sync(store, "ACME", source, today=dt.date(2026, 12, 23))
    keys = [f"consensus:ACME:revenue:2026-10-{day}" for day in ("31", "28")]
    (row,) = store.series(keys[0])
    older = {k: row[k] for k in row.keys() if k != "id"}  # noqa: SIM118
    older |= {"series_key": keys[1], "observed_on": "2026-12-20", "period_end": "2026-10-28"}
    store.add_series([older | {"captured_at": "2026-12-20T21:00:00+00:00"}])
    store.commit()
    assert all(store.series(key, latest_only=True)[0]["value"] for key in keys)
    _reported_revenue(store)
    done = market.sync(store, "ACME", source, today=dt.date(2026, 12, 25))
    for key in keys:
        assert f"estimate_retired:{key}:{market.CLOSED_YEAR}" in done.reasons
        assert store.series(key, latest_only=True)[0]["value"] is None
    for day in ("2026-12-25", "2027-01-10"):
        got = market.current_consensus(store, "ACME", "revenue", day)
        assert list(got) == ["2027-10-31", "2028-10-31"]


def test_the_yahoo_reader_keeps_each_row_s_end_date(monkeypatch: pytest.MonkeyPatch) -> None:
    class Frame:
        def to_dict(self, orient: str) -> dict[str, dict[str, float]]:
            return {"0y": {"avg": 5.0}}

    trend = [{"period": "0y", "endDate": "2026-10-31"}]
    handle = SimpleNamespace(
        earnings_estimate=Frame(),
        revenue_estimate=Frame(),
        eps_trend=Frame(),
        earnings_history=None,
        _analysis=SimpleNamespace(_earnings_trend=trend),
    )

    def ticker(self: market.Yahoo, name: str) -> Any:
        return handle

    monkeypatch.setattr(market.Yahoo, "_ticker", ticker)
    got = market.Yahoo().estimates("ACME")
    assert got["eps"] == got["revenue"] == [{"period": "0y", "avg": 5.0, "endDate": "2026-10-31"}]
    del handle._analysis  # a yfinance without that payload
    assert market.Yahoo().estimates("ACME")["eps"][0]["endDate"] is None


def _estimate(measure: str, end: str, value: float, day: str) -> dict[str, Any]:
    return series_row(f"consensus:ACME:{measure}:{end}", value, day) | {"period_end": end}


def test_a_stale_key_never_shadows_the_current_estimate(store: KernelStore) -> None:
    store.add_series(
        [
            series_row("price:ACME", 120.0, "2026-12-18", "price"),
            _estimate("eps", "2027-11-30", 4.0, "2026-12-16"),  # the old month-end label
            _estimate("eps", "2027-11-01", 6.0, "2026-12-18"),
            _estimate("eps", "2026-11-01", 5.0, "2026-12-18"),
        ]
    )
    rows, gap = valuation.forward(store, "ACME", dt.date(2026, 12, 18))
    assert gap is None and rows["forward_pe"]["value"] == pytest.approx(20.0)
    assert rows["forward_pe"]["period_end"] == "2027-11-01"
    # As known on the earlier day, that label was the current one.
    assert _eps(store, "2026-12-16") == {"2027-11-30": 4.0}


def test_an_estimate_the_newest_syncs_dropped_is_not_current(store: KernelStore) -> None:
    store.add_series(
        [
            series_row("price:ACME", 120.0, "2026-12-18", "price"),
            _estimate("eps", "2027-12-31", 4.0, "2026-12-01"),
            _estimate("revenue", "2027-12-31", 9e9, "2026-12-18"),
        ]
    )
    rows, gap = valuation.forward(store, "ACME", dt.date(2026, 12, 18))
    assert "forward_pe" not in rows and gap == "no_aligned_consensus"
    store.add_series([_estimate("eps", "2027-12-31", 6.0, "2026-12-11")])  # inside the window
    assert _eps(store, "2026-12-18") == {"2027-12-31": 6.0}


def test_a_rebuild_compares_revenue_with_the_current_estimate_only(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    dcf.new(store, "ACME", on="2026-11-20")
    store.add_series(
        [
            _estimate("revenue", "2026-11-30", 1e9, "2026-11-18"),
            _estimate("revenue", "2026-11-01", 14_400e6, "2026-11-20"),
        ]
    )
    store.commit()
    seen = dcf.rebuild(store, "ACME", on="2026-11-21", preview=True)
    assert isinstance(seen, dict)
    (check,) = seen["source"]["consensus_check"]
    assert check["model_over_consensus"] == pytest.approx(0.0)


# --- an estimate its own row contradicts -----------------------------------------------------


@pytest.mark.parametrize(
    ("avg", "detail", "fault"),
    [
        # A year that just closed: the mean and trend rolled on, the range and count did not.
        (19.75, {"analysts": 0, "low": 11.35, "high": 12.38}, "no_analysts"),
        (19.75, {"analysts": 48, "low": 11.35, "high": 12.38}, "outside_own_range"),
        (3.0, {"analysts": 9, "low": 3.5}, "outside_own_range"),
        (3.828, {"analysts": 40, "low": 3.53, "high": 3.91, "trend": {"0": 4.261}},
         "differs_from_own_trend"),
        (4.62, {"analysts": 34, "low": 4.43, "high": 4.88, "trend": {"0": 4.62}}, None),
        (4.62, {"analysts": 34, "trend": {"0": 4.55}}, None),  # within a normal day's drift
        (0.014, {"analysts": 1, "low": 0.01, "high": 0.01, "trend": {"0": 0.01}}, None),  # cents
        (5.0, {"analysts": None}, None),  # what the publisher leaves out proves nothing
        (5.0, {}, None),
    ],
)  # fmt: skip
def test_an_estimate_must_agree_with_its_own_row(
    avg: float, detail: dict[str, Any], fault: str | None
) -> None:
    assert market.estimate_fault(avg, detail) == fault


def test_a_half_updated_estimate_is_kept_as_evidence_but_never_current(store: KernelStore) -> None:
    good = {"avg": 6.0, "low": 5.5, "high": 6.5, "numberOfAnalysts": 20}
    first = _Publisher("2026-11-01", "2026-08-02", {"0y": good, "+1y": good | {"avg": 6.2}})
    assert market.sync(store, "ACME", first, today=dt.date(2026, 12, 17)).reasons == []
    rolled = _Publisher(
        "2026-11-01", "2026-08-02", {"0y": good, "+1y": good | {"avg": 9.0, "numberOfAnalysts": 0}}
    )
    got = market.sync(store, "ACME", rolled, today=dt.date(2026, 12, 18))
    key = "consensus:ACME:eps:2027-11-01"
    assert got.status == "ok" and got.reasons == [f"estimate_rejected:{key}:no_analysts"]
    (last,) = store.series(key, latest_only=True)  # what a direct read of the key now sees
    detail = json.loads(last["detail_json"])
    assert last["value"] is None and (detail["published"], detail["rejected"]) == (
        9.0, "no_analysts",
    )  # fmt: skip
    assert _eps(store, "2026-12-18") == {"2026-11-01": 6.0}
    assert _eps(store, "2026-12-17") == {"2026-11-01": 6.0, "2027-11-01": 6.2}


def test_a_half_updated_estimate_stored_before_the_check_is_not_current(store: KernelStore) -> None:
    bad = _estimate("eps", "2027-11-01", 19.75, "2026-12-18")
    bad["detail_json"] = json.dumps({"analysts": 0, "low": 11.35, "high": 12.38})
    store.add_series([series_row("price:ACME", 120.0, "2026-12-18", "price"), bad])
    rows, gap = valuation.forward(store, "ACME", dt.date(2026, 12, 18))
    assert "forward_pe" not in rows and gap == "no_aligned_consensus"


# --- the fourth quarter's GAAP EPS -----------------------------------------------------------


def _facts(store: KernelStore, metric: str, unit: str, rows: list[tuple[str, str, float]]) -> None:
    store.begin()
    store.ensure_metrics([{"key": metric, "family": "financial", "label": metric[4:]}])
    store.insert_rows(
        "facts",
        [
            {
                "issuer_id": 1,
                "metric_key": metric,
                "period_end": end,
                "period_type": kind,
                "dims_json": "{}",
                "value": value,
                "unit": unit,
                "kind": "reported",
                "status": "admitted",
            }
            for end, kind, value in rows
        ],
    )
    store.commit()


def _split(day: str, ratio: float, close: float = 20.0) -> dict[str, Any]:
    return series_row("price:ACME", close, day, "price") | {
        "detail_json": json.dumps({"split": ratio})
    }


YEAR_EPS = [
    ("2025-03-31", "Q1", 0.83),
    ("2025-06-30", "Q2", 0.63),
    ("2025-09-30", "Q3", 3.11),
    ("2025-12-31", "FY", 4.73),
]


def _gaap(store: KernelStore, quarter: str) -> float | None:
    found = market.gaap_eps(store, "ACME", quarter)
    return found and found.value


def test_a_fourth_quarter_miss_against_an_adjusted_estimate_is_marked(store: KernelStore) -> None:
    _facts(store, "fin:eps_diluted", "USD/shares", YEAR_EPS)
    assert _gaap(store, "2025-12-31") == pytest.approx(0.16)
    assert _gaap(store, "2025-09-30") == 3.11  # a reported quarter as before
    assert market.gaap_eps(store, "ACME", "2024-12-31") is None
    surprise = {"period": "2025-12-31", "epsActual": 0.14, "epsEstimate": 0.775,
                "surprisePercent": -0.8194}  # fmt: skip
    (row,) = market.consensus_rows(
        "ACME", {"surprise": [surprise]}, {}, "2026-11-20", "2026-11-20T00:00:00+00:00",
        gaap=lambda quarter: market.gaap_eps(store, "ACME", quarter),
    )  # fmt: skip
    assert json.loads(row["detail_json"])["basis"] == market.MIXED_BASIS
    store.add_series([row | {"detail_json": json.dumps({"actual": 0.14})}])  # an unmarked old row
    assert sweep.surprise(store, "ACME", "2025-12-31") is None
    assert not facts.get(store, "ACME", ["fin:eps_diluted"], period_type="Q4").facts  # not stored


@pytest.mark.parametrize(
    ("scale", "quarter", "actual", "mixed"),
    [
        (1, "2025-12-31", 0.135, True),  # 0.025 from 0.16: rounding alone can do that
        (1, "2025-12-31", 0.30, False),  # an adjusted actual
        (10, "2025-12-31", 1.52, True),  # a year of 47.30: shares bought back move it by cents
        (10, "2025-12-31", 2.00, False),
        (10, "2025-09-30", 31.12, True),
        (10, "2025-09-30", 31.18, False),  # a stated quarter keeps the tight match
    ],
)
def test_a_derived_quarter_is_matched_as_loosely_as_it_is_known(
    store: KernelStore, scale: int, quarter: str, actual: float, mixed: bool
) -> None:
    rows = [(end, kind, value * scale) for end, kind, value in YEAR_EPS]
    _facts(store, "fin:eps_diluted", "USD/shares", rows)
    found = market.mixed_basis(actual, -40.0, lambda: market.gaap_eps(store, "ACME", quarter))
    assert found is mixed


@pytest.mark.parametrize("day", ["2025-07-15", "2026-04-06"])  # in the year; before a restatement
def test_a_split_leaves_no_fourth_quarter_figure(store: KernelStore, day: str) -> None:
    _facts(store, "fin:eps_diluted", "USD/shares", YEAR_EPS)
    store.add_series([_split("2024-06-03", 2.0)])  # before the year began: no effect
    assert _gaap(store, "2025-12-31") == pytest.approx(0.16)
    store.add_series([_split(day, 25.0)])
    assert market.gaap_eps(store, "ACME", "2025-12-31") is None


def test_a_missing_quarter_leaves_no_fourth_quarter_figure(store: KernelStore) -> None:
    _facts(store, "fin:eps_diluted", "USD/shares", YEAR_EPS[1:])
    assert market.gaap_eps(store, "ACME", "2025-12-31") is None


# --- the trailing P/E across a split ---------------------------------------------------------

QUARTER_ENDS = ("03-31", "06-30", "09-30", "12-31")


def _split_history(
    store: KernelStore, day: str, counts: dict[str, float], cap: float | None
) -> dict[str, Any]:
    """A company that earns 1.00 a share a year on 4,000m of today's shares and closes at 20.00
    (as the publisher rebases it) every month, with a 10-for-1 split on ``day``. Its share
    counts are 400m unless ``counts`` says otherwise. The stored trailing P/E details."""
    quarters = [
        (f"{year}-{end}", f"Q{q}")
        for year in range(2022, 2027)
        for q, end in enumerate(QUARTER_ENDS, 1)
        if f"{year}-{end}" <= Q3
    ]
    _facts(store, "fin:net_income", "USD", [(end, kind, 1_000e6) for end, kind in quarters])
    _facts(
        store,
        "fin:weighted_avg_shares_diluted",
        "shares",
        [(end, kind, counts.get(end, 400e6)) for end, kind in quarters],
    )
    months = [f"{y}-{m:02d}-20" for y in range(2023, 2027) for m in range(1, 13)]
    store.add_series(
        [series_row("price:ACME", 20.0, m, "price") for m in months if m <= "2026-11-20"]
        + [_split(day, 10.0)]
        + ([series_row("market_cap:ACME", cap, "2026-11-20", "price")] if cap else [])
    )
    rows, gap = valuation.trailing_pe(store, "ACME", dt.date(2026, 11, 20))
    assert gap is None and rows["trailing_pe"]["value"] == pytest.approx(20.0)
    past = json.loads(rows["trailing_pe_percentile"]["detail_json"])
    assert past["first_month"] <= min(past["low_on"], past["high_on"])
    assert past["last_month"] >= max(past["low_on"], past["high_on"])
    assert (past["low"], past["high"]) == (pytest.approx(20.0), pytest.approx(20.0))
    return json.loads(rows["trailing_pe"]["detail_json"])


@pytest.mark.parametrize("cap", [None, 80_000e6])
def test_each_share_count_from_before_a_split_is_put_on_the_closes_basis_once(
    store: KernelStore, cap: float | None
) -> None:
    # Later filings restated 2024-06-30 and 2024-12-31 but not the quarters around them.
    after = ("2024-06-30", "2024-12-31", "2025-06-30", "2025-09-30", "2025-12-31",
             "2026-03-31", "2026-06-30", Q3)  # fmt: skip
    detail = _split_history(store, "2025-06-16", dict.fromkeys(after, 4_000e6), cap)
    assert "split_factor" not in detail  # the latest count is already on it


@pytest.mark.parametrize("cap", [None, 80_000e6])
def test_a_split_after_the_latest_quarter_moves_every_count(
    store: KernelStore, cap: float | None
) -> None:
    assert _split_history(store, "2026-11-02", {}, cap)["split_factor"] == 10.0


def test_a_quarter_reported_after_the_split_that_followed_it_is_not_moved(
    store: KernelStore,
) -> None:
    detail = _split_history(store, "2026-10-06", {Q3: 4_000e6}, 80_000e6)
    assert "split_factor" not in detail


# --- one current figure for a day ------------------------------------------------------------


def test_a_same_day_correction_supersedes_the_figure_it_replaces(store: KernelStore) -> None:
    day, key = dt.date(2026, 11, 20), "valuation:ACME:trailing_pe_percentile"
    old = _split_history(store, "2026-11-02", {}, None)
    (before,) = store.series(key)
    assert json.loads(before["detail_json"])["split_basis"] == [["2026-11-02", 10.0]]
    valuation.trailing_pe(store, "ACME", day)
    assert [r["id"] for r in store.series(key)] == [before["id"]]  # nothing changed: reused
    store.add_series(  # the publisher corrects the split to 5-for-1
        [_split("2026-11-02", 5.0) | {"captured_at": "2026-11-20T00:00:00+00:00"}]
    )
    rows, _ = valuation.trailing_pe(store, "ACME", day)
    after = rows["trailing_pe_percentile"]
    assert after["supersedes_id"] == before["id"] and after["detail_json"] != before["detail_json"]
    assert old["split_factor"] == 10.0
    marks = store.conn.execute(
        "SELECT COUNT(*) FROM series s WHERE series_key = ? AND NOT EXISTS "
        "(SELECT 1 FROM series n WHERE n.supersedes_id = s.id)",
        (key,),
    ).fetchone()
    assert marks[0] == 1 and store.series(key)[0]["id"] == after["id"]
    assert store.series_by_id([before["id"]])[0]["value"] == before["value"]  # kept as evidence


# --- the peer median -------------------------------------------------------------------------


def _peer_group(store: KernelStore, monkeypatch: pytest.MonkeyPatch, priced: dict[str, float]):
    """ACME's curated set (AA, BB, CC and DD in the median, EE beside it); ``priced`` gives the
    forward P/E of the names that have one."""
    entry = {
        "basis": "widget makers",
        "median": ["AA", "BB", "CC", "DD"],
        "shown": [{"ticker": "EE", "reason": "half the size"}],
        "excluded_sectors": ["gadgets"],
    }
    monkeypatch.setattr(valuation, "_peer_file", lambda: {"ACME": entry, "FLAT": ["AA", "BB"]})
    day = "2026-11-20"
    for name, multiple in priced.items():
        store.add_series(
            [
                series_row(f"price:{name}", multiple, day, "price"),
                series_row(f"consensus:{name}:eps:2027-12-31", 1.0, day)
                | {"period_end": "2027-12-31"},
            ]
        )
    return valuation.compute(store, "ACME", dt.date.fromisoformat(day))


def test_the_peer_median_names_who_is_in_it_and_who_is_beside_it(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    v = _peer_group(store, monkeypatch, {"AA": 10.0, "BB": 20.0, "DD": 40.0, "EE": 90.0})
    row = v.rows["peer_median"]
    detail = json.loads(row["detail_json"])
    assert row["value"] == 20.0 and [p["ticker"] for p in v.shown] == ["EE"]
    assert (detail["used"], detail["missing"]) == (["AA", "BB", "DD"], ["CC"])
    assert detail["basis"] == "widget makers" and detail["shown"] == {"EE": "half the size"}
    section = valuation.line(store, "ACME", dt.date(2026, 11, 20))
    assert "median 20.0x" in section and "Shown beside that median, not in it: EE 90.0x" in section
    assert artifacts.check(store, section, require_case=False)[0] == []


def test_two_peers_make_no_median(store: KernelStore, monkeypatch: pytest.MonkeyPatch) -> None:
    v = _peer_group(store, monkeypatch, {"AA": 10.0, "BB": 20.0, "EE": 90.0})
    evidence = valuation.cited(v.rows["peer_median"])
    assert evidence["value"] is None and evidence["unavailable"]["reason"] == "too_few_peers"
    assert evidence["unavailable"]["used"] == ["AA", "BB"]
    assert evidence["unavailable"]["missing"] == ["CC", "DD"]
    section = valuation.line(store, "ACME", dt.date(2026, 11, 20))
    assert "fewer than three peers have a stored multiple" in section and "median" not in section
    assert artifacts.check(store, section, require_case=False)[0] == []


def test_the_market_sync_reads_the_median_and_the_shown_peers(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _peer_group(store, monkeypatch, {})
    asked: list[tuple[str, bool]] = []

    def sync(_: KernelStore, ticker: str, *__: Any, peer: bool = False, **___: Any) -> Any:
        asked.append((ticker, peer))
        return market.Synced(ticker, "ok")

    monkeypatch.setattr(market, "Yahoo", lambda: None)
    monkeypatch.setattr(market, "sync", sync)
    valuation.sync_market(store, ["ACME", "AA"], dt.date(2026, 11, 20))
    assert asked == [("ACME", False), ("AA", False), *((p, True) for p in ("BB", "CC", "DD", "EE"))]
    assert valuation.peers("FLAT") == ["AA", "BB"]  # a plain list still works
    assert valuation.peer_set("FLAT") == {
        "basis": None, "median": ["AA", "BB"], "shown": [], "excluded_sectors": [],
    }  # fmt: skip


def test_the_market_sync_fetches_peers_once_per_day(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _peer_group(store, monkeypatch, {})
    day, next_day = dt.date(2026, 11, 20), dt.date(2026, 11, 21)
    # BB already has market_cap today; CC has only a price row (as risk.sync writes).
    store.add_series(
        [
            series_row("market_cap:BB", 1_000.0, day.isoformat(), "price"),
            series_row("price:CC", 20.0, day.isoformat(), "price"),
        ]
    )
    asked: list[tuple[str, bool]] = []

    def sync(_: KernelStore, ticker: str, *__: Any, peer: bool = False, **___: Any) -> Any:
        asked.append((ticker, peer))
        return market.Synced(ticker, "ok")

    monkeypatch.setattr(market, "Yahoo", lambda: None)
    monkeypatch.setattr(market, "sync", sync)
    valuation.sync_market(store, ["ACME", "AA"], day)
    assert asked == [("ACME", False), ("AA", False), *((p, True) for p in ("CC", "DD", "EE"))]
    asked.clear()
    valuation.sync_market(store, ["ACME", "AA"], next_day)
    assert asked == [("ACME", False), ("AA", False), *((p, True) for p in ("BB", "CC", "DD", "EE"))]


# --- free cash flow of a lender --------------------------------------------------------------


@pytest.mark.parametrize(
    ("engine", "lends"),
    [("fcff", False), ("holdco_sotp", False), *((e, True) for e in sorted(valuation.CREDIT_ENGINES))],
)  # fmt: skip
def test_a_lender_has_no_free_cash_flow_yield(store: KernelStore, engine: str, lends: bool) -> None:
    assert engine in dcf.ENGINES
    for metric, value in (("net_cash_from_operating", 60e6), ("capital_expenditure", -10e6)):
        rows = [("2025-12-31", "Q4", value), ("2026-03-31", "Q1", value),
                ("2026-06-30", "Q2", value), (Q3, "Q3", value)]  # fmt: skip
        _facts(store, f"fin:{metric}", "USD", rows)
    store.add_series(
        [
            series_row("market_cap:ACME", 2_000e6, "2026-11-20", "price"),
            series_row(f"dcf:ACME:{engine}", 30.0, "2026-12-01", "dcf"),  # it lent before this too
        ]
    )
    row, _, gap = valuation.fcf_yield(store, "ACME", dt.date(2026, 11, 20))
    if lends:
        assert row is None and gap == "not_meaningful_for_a_lender"
        section = valuation.line(store, "ACME", dt.date(2026, 11, 20))
        assert "FCF yield: not meaningful for a lender" in section
        assert "free-cash-flow yield on" not in section
    else:
        assert gap is None and row is not None and row["value"] == pytest.approx(0.1)


# --- one sign for the DCF upside -------------------------------------------------------------

KERNEL = Path(dcf.__file__).parent
UPSIDE = json.loads((KERNEL / "evals" / "dcf_upside.json").read_text("utf-8"))


@pytest.mark.parametrize("case", UPSIDE["cases"], ids=lambda case: case["id"])
def test_the_dcf_upside_has_one_sign_everywhere(store: KernelStore, case: dict[str, Any]) -> None:
    day = "2026-11-20"
    before = store.add_series(  # a figure of the old formula, cited by an older report
        [series_row("valuation:ACME:dcf_gap", 0.25, "2026-11-01", "valuation")]
    )
    store.add_series(
        [
            series_row("price:ACME", case["price"], day, "price"),
            series_row("dcf:ACME:fcff", case["dcf"], day, "dcf"),
        ]
    )
    v = valuation.compute(store, "ACME", dt.date.fromisoformat(day))
    assert v.rows["dcf_upside"]["value"] == pytest.approx(case["upside"], abs=1e-4)
    assert v.rows["dcf_upside"]["series_key"] == "valuation:ACME:dcf_upside"
    section = valuation.line(store, "ACME", dt.date.fromisoformat(day))
    assert case["says"] in section and case["side"] in section
    assert case.get("review", "The latest DCF (") in section
    assert ("DCF not" in section) == ("review" in case)
    assert artifacts.check(store, section, require_case=False)[0] == []
    old = f"The price is {case['old_figure']} from the DCF value {v.cite('dcf_upside')}."
    assert [f.reason for f in artifacts.check(store, old, require_case=False)[0]] == [
        "figure_not_in_cited_source"
    ]
    assert [r["id"] for r in store.series("valuation:ACME:dcf_gap")] == before  # kept, not added to


@pytest.mark.parametrize("name", UPSIDE["skills"])
def test_each_writer_prompt_states_the_upside_formula(name: str) -> None:
    own = (KERNEL / "skills" / name / "SKILL.md").read_text("utf-8")  # without its includes
    assert "`dcf_upside` = `DCF / price - 1`" in own
    assert "dcf_gap" not in loop.skill(name)


@pytest.mark.usefixtures("semiannual_issuer")
def test_trailing_pe_converts_non_usd_quote_with_fx_rate(tmp_path: Path) -> None:
    """M-60: 9999.HK (USD reporting, HKD quote) computes trailing P/E via stored FX rate."""
    store = KernelStore.create(tmp_path / "m60_pe.db")
    store.begin()
    iid = store.ensure_issuer("9999.HK")
    store.ensure_metrics(
        [
            {"key": "fin:net_income", "family": "financial", "label": "net_income"},
            {"key": "fin:weighted_avg_shares_diluted", "family": "financial", "label": "shares"},
        ]
    )
    for end, pt in (
        ("2025-12-31", "Q4"),
        ("2026-03-31", "Q1"),
        ("2026-06-30", "Q2"),
        ("2026-09-30", "Q3"),
    ):
        store.insert_one(
            "facts",
            {
                "issuer_id": iid,
                "metric_key": "fin:net_income",
                "period_end": end,
                "period_type": pt,
                "dims_json": "{}",
                "value": 50e6,
                "unit": "USD",
                "currency": "USD",
                "kind": "reported",
                "status": "admitted",
                "captured_at": "2026-11-01",
            },
        )
    store.insert_one(
        "facts",
        {
            "issuer_id": iid,
            "metric_key": "fin:weighted_avg_shares_diluted",
            "period_end": "2026-09-30",
            "period_type": "Q3",
            "dims_json": "{}",
            "value": 100e6,
            "unit": "shares",
            "currency": None,
            "kind": "reported",
            "status": "admitted",
            "captured_at": "2026-11-01",
        },
    )
    # TTM EPS = $200M / 100M = $2.00 USD = 15.60 HKD; price = 156.0 HKD -> P/E = 10.0x
    store.add_series(
        [
            {
                "series_key": "price:9999.HK",
                "ticker": "9999.HK",
                "kind": "price",
                "observed_on": "2026-12-01",
                "value": 156.0,
                "unit": "per_share",
                "currency": "HKD",
                "publisher": "yahoo",
                "detail_json": None,
                "captured_at": "2026-12-01T00:00:00Z",
                "supersedes_id": None,
            },
            {
                "series_key": "fx:HKDUSD",
                "ticker": "HKDUSD",
                "kind": "fx",
                "observed_on": "2026-12-01",
                "value": 1.0 / 7.8,
                "unit": "ratio",
                "currency": "USD",
                "publisher": "yahoo",
                "detail_json": None,
                "captured_at": "2026-12-01T00:00:00Z",
                "supersedes_id": None,
            },
        ]
    )
    store.commit()
    rows, gap = valuation.trailing_pe(store, "9999.HK", dt.date(2026, 12, 1))
    assert gap == "short_multiple_history" and rows["trailing_pe"]["value"] == pytest.approx(
        10.0, rel=1e-4
    )
    store.close()
