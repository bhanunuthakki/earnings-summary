"""The DCF balance-sheet bridge, the stock compensation basis and the fiscal year of a consensus
estimate: each amount counted once, on one basis, for the year it belongs to. Synthetic data."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kernel import dcf, dcf_assume, extract, facts, llm, market, reader, valuation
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
