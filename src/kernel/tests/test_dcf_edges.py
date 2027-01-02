"""DCF edges against legacy: the assumption pass keeps legacy's prose and per-driver records
(gated, stored with the saved run), and a full rebuild works on every engine, refreshing what
legacy's builders re-read after a print and naming every input it keeps. Synthetic data only."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import __main__ as cli
from kernel import dcf, dcf_assume, facts, llm, loop
from kernel.store import KernelStore
from kernel.tests.dcf_synthetic import BANK, FCFF, FINTECH, HOLDCO, MELI, ONON, PLATFORM
from kernel.tests.test_k7 import seedable, series_row

DRIVERS = (
    "segments.Core.near_term_growth",
    "segments.New.near_term_growth",
    "near_term_op_margin",
    "terminal_op_margin",
    "exit_multiple_y5",
    "exit_multiple",
)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    kernel.commit()
    yield kernel
    kernel.close()


def revenue_cite(store: KernelStore) -> str:
    found = facts.get(store, "ACME", ["fin:revenue"]).facts
    return max((f for f in found if f.period_type == "FY"), key=lambda f: f.period_end).cite


def assumption_record(field: str, cite: str, **over: Any) -> dict[str, Any]:
    return {
        "field": field,
        "anchor_class": "reported_fact",
        "anchor": f"FY2025 revenue was $12.0 billion {cite}.",
        "counter_argument": "Competition could slow growth below the proposal.",
        "confidence": "medium",
        "observable": "The quarterly release.",
    } | over


def assumption_answer(cite: str, **over: Any) -> dict[str, Any]:
    return {
        "segments": {"Core": {"near_term_growth": 0.10, "terminal_growth": 0.03},
                     "New": {"near_term_growth": 0.25, "terminal_growth": 0.05}},
        "near_term_op_margin": 0.22, "terminal_op_margin": 0.28, "tax_rate": 0.21,
        "capex_pct_revenue": 0.05, "terminal_capex_da": 1.0, "terminal_method": "Exit multiple",
        "exit_basis": "EV/EBIT", "exit_multiple_y5": 18.0, "exit_multiple": 16.0,
        "terminal_growth_g": 0.03,
        "narrative": f"Revenue was $12.0 billion {cite}. Growth fades as the base gets larger.",
        "reasoning": "Margins expand through operating leverage.",
        "consensus_comparison": "No consensus revenue is stored, so no gap is measured.",
        "assumption_records": [assumption_record(f, cite) for f in DRIVERS],
    } | over  # fmt: skip


def _propose(store: KernelStore, answer: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    seen: list[str] = []

    def fake(prompt: str) -> llm.Completion:
        seen.append(prompt)
        return llm.Completion(text=json.dumps(answer), model="test")

    return dcf_assume.propose(store, "ACME", on="2026-11-29", complete=fake), seen


def _fcff(store: KernelStore) -> str:
    seedable(store, "ACME", 1, 2_400e6)
    dcf.save(store, "ACME", "fcff", FCFF, on="2026-11-01", source={})
    store.commit()
    return revenue_cite(store)


def test_the_assumption_pass_keeps_legacy_prose_and_a_record_beside_each_edit(
    store: KernelStore,
) -> None:
    cite = _fcff(store)
    bad = assumption_answer(cite, reasoning="Margins reach 30% by the terminal year.")
    bad_got, seen = _propose(store, bad)
    assert "assumption_records" in seen[0] and "consensus_comparison" in seen[0]
    assert bad_got["changes"]["near_op_margin"] == "0.22"
    assert bad_got["why"]["near_op_margin"]["anchor"].endswith(f"{cite}.")
    assert set(bad_got["why"]) == {"seg:Core:near", "seg:New:near", "near_op_margin",
                                   "terminal_op_margin", "exit_multiple_y5", "exit_multiple"}  # fmt: skip
    assert set(bad_got["prose"]) == {"narrative", "consensus_comparison"}
    assert bad_got["withheld"]["reasoning"][0]["reason"] == "uncited_figure"  # the gate held it
    assert any("reasoning: withheld" in i for i in bad_got["record_issues"])
    assert len(store.series("dcf:ACME:fcff")) == 1  # a preview stores no run
    with pytest.raises(dcf.DcfError, match=r"cannot be saved|withheld"):
        dcf_assume.save(store, "ACME", bad_got, on="2026-11-29")

    answer = assumption_answer(cite)
    got, _ = _propose(store, answer)
    assert got["record_issues"] == [] and got["withheld"] == {}
    row = dcf_assume.save(store, "ACME", got, on="2026-11-29")
    store.commit()
    detail = json.loads(row["detail_json"])
    kept = detail["source"]["assumption_pass"]
    assert detail["inputs"]["near_op_margin"] == 0.22 and detail["source"]["kind"] == "owner_edit"
    assert kept["prose"]["narrative"] == answer["narrative"]
    assert kept["why"]["exit_multiple"]["counter_argument"].startswith("Competition")
    assert kept["model"] == "test" and len(kept["prompt_sha256"]) == 64
    with pytest.raises(dcf.DcfError, match="run changed"):
        dcf_assume.save(store, "ACME", got, on="2026-11-29")


def test_an_incomplete_or_ungrounded_proposal_previews_but_cannot_be_saved(
    store: KernelStore,
) -> None:
    cite = _fcff(store)
    records = [assumption_record(f, cite) for f in DRIVERS[:-1]]  # no exit_multiple record
    records[0] |= {"anchor_class": "judgment", "confidence": "high"}
    records[1] |= {"anchor": "Growth was 40% last year."}  # an uncited figure
    records.append(assumption_record("beta", cite))
    got, _ = _propose(
        store, assumption_answer(cite, consensus_comparison="", assumption_records=records)
    )
    issues = " | ".join(got["record_issues"])
    for expected in (
        "consensus_comparison is empty",
        "a judgment anchor cannot carry high confidence",
        "record for unknown field 'beta'",
        "missing record for exit_multiple",
    ):
        assert expected in issues
    assert "anchor" not in got["why"]["seg:New:near"]
    assert got["why"]["seg:New:near"]["withheld"][0]["reason"] == "uncited_figure"
    assert got["changes"] and got["preview"]["base"] > 0  # the numbers still preview
    with pytest.raises(dcf.DcfError, match="cannot be saved"):
        dcf_assume.save(store, "ACME", got, on="2026-11-29")


def _price(store: KernelStore, value: float) -> str:
    store.begin()
    (sid,) = store.add_series(
        [{**series_row("price:ACME", value, "2026-11-28", "price"), "unit": "USD"}]
    )
    store.commit()
    return f"[s:{sid}]"


@pytest.mark.parametrize(
    ("engine", "inputs"),
    [
        ("meli_sotp", MELI),
        ("platform_fcfe", PLATFORM),
        ("holdco_sotp", HOLDCO),
        ("fintech_sotp", FINTECH),
        ("onon_economic_fcff", ONON),
        ("bank_excess_return", BANK),
    ],
)
def test_a_rebuild_works_on_every_engine_and_names_what_it_keeps(
    store: KernelStore, engine: str, inputs: dict[str, Any]
) -> None:
    dcf.save(store, "ACME", engine, inputs, on="2026-11-01", source={})
    store.commit()
    cite = _price(store, inputs["price"] * 1.1)
    seen = dcf.rebuild(store, "ACME", on="2026-11-29", preview=True)
    assert isinstance(seen, dict)
    source = seen["source"]
    assert source["refreshed"] == {"price": cite}  # no reported facts stored: only the price
    assert source["not_refreshed"][0] == dcf.NOT_REFRESHED[engine]
    assert {k: v for k, v in seen["inputs"].items() if k != "price"} == {
        k: v for k, v in inputs.items() if k != "price"
    }
    row = dcf.rebuild(store, "ACME", on="2026-11-29")
    assert not isinstance(row, dict)
    detail = json.loads(row["detail_json"])
    assert detail["engine"] == engine and detail["source"]["kind"] == "full_refresh"
    assert detail["inputs"]["price"] == pytest.approx(inputs["price"] * 1.1)


def _bank_facts(store: KernelStore, unit: str) -> None:
    store.begin()
    store.insert_rows(
        "documents",
        [{"id": 1, "issuer_id": 1, "kind": "sec_annual_report", "source": "sec_edgar"}],
    )
    values = {
        "fin:total_stockholders_equity": (15_000e6, unit),
        "fin:weighted_avg_shares_diluted": (4_900e6, "shares"),
    }
    store.insert_rows(
        "metrics", [{"key": k, "family": "financial", "label": k[4:]} for k in values]
    )
    store.insert_rows(
        "facts",
        [
            {"issuer_id": 1, "metric_key": key, "period_end": "2025-12-31", "period_type": "FY",
             "dims_json": "{}", "value": value, "unit": u, "raw_value_text": str(value),
             "kind": "reported", "document_id": 1, "extractor": "kernel.extract.test",
             "status": "admitted"}
            for key, (value, u) in values.items()
        ],
    )  # fmt: skip
    store.commit()


def test_a_bank_rebuild_takes_reported_equity_and_shares_like_legacy_load_actuals(
    store: KernelStore,
) -> None:
    _bank_facts(store, "USD")
    _price(store, 16.0)
    dcf.save(store, "ACME", "bank_excess_return", BANK, on="2026-11-01", source={})
    store.commit()
    seen = dcf.rebuild(store, "ACME", on="2026-11-29", preview=True)
    assert isinstance(seen, dict)
    inputs, source = seen["inputs"], seen["source"]
    assert (inputs["equity"], inputs["shares"], inputs["price"]) == (15_000.0, 4_900.0, 16.0)
    assert set(source["refreshed"]) == {"equity", "shares", "price"}
    assert inputs["book"] == BANK["book"] and "book" in source["kept"]
    assert source["facts_period_end"] == "2025-12-31"
    # A non-USD run is not mixed with USD-reported equity: kept, and said so.
    dcf.save(
        store, "ACME", "bank_excess_return", {**BANK, "fx_to_usd": 0.2}, on="2026-11-02", source={}
    )
    store.commit()
    other = dcf.rebuild(store, "ACME", on="2026-11-29", preview=True)
    assert isinstance(other, dict)
    assert other["inputs"]["equity"] == BANK["equity"]
    assert "equity is reported in USD and the run is not" in " ".join(
        other["source"]["not_refreshed"]
    )


def test_a_multi_segment_rebuild_says_it_keeps_the_segment_bases(store: KernelStore) -> None:
    cite = _fcff(store)
    seen = dcf.rebuild(store, "ACME", on="2026-11-29", preview=True)
    assert isinstance(seen, dict)
    (note,) = seen["source"]["not_refreshed"]
    assert note.startswith("segment revenue bases kept") and cite in note
    assert seen["inputs"]["seg:Core:base"] == FCFF["seg:Core:base"]
    dcf.save(store, "ACME", "legacy_value", {"value_per_share": 5.0}, on="2026-11-30", source={})
    store.commit()
    with pytest.raises(dcf.DcfError, match="no model to rebuild"):
        dcf.rebuild(store, "ACME", on="2026-11-30")


def _segment(member: str, end: str, value: float, axis: str = "segment") -> dict[str, Any]:
    row = _reported("segment:revenue", "FY", end, value)
    return row | {"dims_json": json.dumps({axis: member})}


def _segments(store: KernelStore, *rows: dict[str, Any]) -> None:
    store.begin()
    store.ensure_metrics([{"key": "segment:revenue", "family": "financial", "label": "revenue"}])
    store.insert_rows("facts", list(rows))
    store.commit()


def test_a_multi_segment_rebuild_takes_each_segment_from_the_new_year(store: KernelStore) -> None:
    _fcff(store)  # FY2025 revenue is $12.0 billion; the run starts from an older year
    core, new = (float(FCFF[f"seg:{s}:base"]) * 1e6 for s in ("Core", "New"))
    _segments(
        store,
        _segment("Core", "2024-12-31", core),
        _segment("Fresh Name", "2024-12-31", new),  # "New", renamed by the company
        _segment("CORE", "2025-12-31", 9e9),
        _segment("Fresh Name", "2025-12-31", 3e9),
        _segment("United States", "2025-12-31", 12e9, "geography"),
    )
    seen = dcf.rebuild(store, "ACME", on="2026-11-29", preview=True)
    assert isinstance(seen, dict)
    assert (seen["inputs"]["seg:Core:base"], seen["inputs"]["seg:New:base"]) == (9_000.0, 3_000.0)
    assert seen["source"]["not_refreshed"] == []
    assert seen["source"]["refreshed"]["seg:New:base"].startswith("[f:")
    assert seen["inputs"]["seg:Core:near"] == FCFF["seg:Core:near"]  # the owner's growth stays


def test_a_rebuild_never_mixes_two_years_of_segment_revenue(store: KernelStore) -> None:
    _fcff(store)
    _segments(store, _segment("Core", "2025-12-31", 9e9))
    seen = dcf.rebuild(store, "ACME", on="2026-11-29", preview=True)
    assert isinstance(seen, dict)
    assert "no reported revenue for New" in seen["source"]["not_refreshed"][0]
    assert seen["inputs"]["seg:Core:base"] == FCFF["seg:Core:base"]
    _segments(store, _segment("New", "2025-12-31", 1e9))  # 10 of the 12 reported billions
    seen = dcf.rebuild(store, "ACME", on="2026-11-29", preview=True)
    assert isinstance(seen, dict)
    assert "add up to 10,000m, not the total" in seen["source"]["not_refreshed"][0]
    assert seen["inputs"]["seg:New:base"] == FCFF["seg:New:base"]


def test_one_small_unreported_segment_takes_the_rest(store: KernelStore) -> None:
    _fcff(store)
    small = {**FCFF, "seg:New:base": 5.0}  # hedging or eliminations: no line of its own
    dcf.save(store, "ACME", "fcff", small, on="2026-11-02", source={})
    store.commit()
    _segments(store, _segment("Core", "2025-12-31", 12.05e9))
    seen = dcf.rebuild(store, "ACME", on="2026-11-29", preview=True)
    assert isinstance(seen, dict)
    assert seen["inputs"]["seg:New:base"] == pytest.approx(-50.0)
    assert seen["source"]["not_refreshed"] == []


# --- the base inputs: the year, the share count and both sides of the balance sheet ----------

REVENUE, SHARES = "fin:revenue", "fin:weighted_avg_shares_diluted"
CASH, DEBT = "fin:cash_and_equivalents", "fin:long_term_debt"
YEAR_2025 = ("2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31")


def _add(store: KernelStore, *rows: dict[str, Any]) -> None:
    store.begin()
    store.insert_rows("facts", list(rows))
    store.commit()


def _year(*millions: float) -> list[dict[str, Any]]:
    """Fiscal 2025 revenue by quarter, from the first."""
    ends = zip(YEAR_2025, millions, strict=False)
    return [_reported(REVENUE, f"Q{n}", end, m * 1e6) for n, (end, m) in enumerate(ends, 1)]


def _count(end: str, millions: float, **over: Any) -> dict[str, Any]:
    return _reported(SHARES, "Q3", end, millions * 1e6) | {"unit": "shares"} | over


@pytest.mark.parametrize(
    ("quarters", "said"),
    [
        ((10_000, 10_500, 11_000, 11_600), "4 quarters on file add up to 43,100m"),
        ((2_000, 2_000, 2_000, 2_000), "4 quarters on file add up to 8,000m"),
        ((10_000, 10_500, 11_000), "3 quarters on file add up to 31,500m"),  # more than the year
        ((3_000, 3_000, 3_000, 3_300), None),  # 2.4% apart
        ((3_000, 3_000, 3_000), None),
        ((), None),
    ],
)
def test_an_annual_base_its_own_quarters_contradict_is_refused(
    store: KernelStore, quarters: tuple[float, ...], said: str | None
) -> None:
    seedable(store, "ACME", 1, 2_400e6)  # FY2025 revenue 12,000m
    dcf.new(store, "ACME", on="2026-11-20")
    store.commit()
    _add(store, _reported(REVENUE, "Q4", "2024-12-31", 9e9), *_year(*quarters))
    if said is None:
        assert dcf.seed(store, "ACME", on="2026-11-20")[0]["seg:Total company:base"] == 12_000
        return
    for start in (dcf.new, dcf.rebuild):
        with pytest.raises(dcf.DcfError, match=f"is 12,000m .* but its {said}"):
            start(store, "ACME", on="2026-11-21", preview=True)


def test_a_negative_derived_quarter_does_not_hide_a_wrong_year(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    *nine_months, last = _year(10_000, 10_500, 11_000, -19_500)  # the year less nine months
    _add(store, *nine_months, last | {"kind": "derived"})
    with pytest.raises(dcf.DcfError, match="3 quarters on file add up to 31,500m"):
        dcf.seed(store, "ACME", on="2026-11-20")


def test_a_stale_annual_base_is_refused(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    assert dcf.seed(store, "ACME", on="2027-04-05")[0]["seg:Total company:base"] == 12_000
    _add(store, _reported(REVENUE, "FY", "2027-12-31", 20e9))  # a year that has not ended
    with pytest.raises(dcf.DcfError, match="revenue on file is for 2025-12-31, 461 days"):
        dcf.seed(store, "ACME", on="2027-04-06")


@pytest.mark.parametrize(
    ("later", "used"),
    [(750.0, 500.0), (12_500.0, 12_500.0), (50.0, 50.0)],  # issued shares; 25 for 1; 1 for 10
)
def test_a_split_after_the_year_end_takes_the_newer_share_count(
    store: KernelStore, later: float, used: float
) -> None:
    seedable(store, "ACME", 1, 2_400e6)  # 500m shares for FY2025
    _add(
        store,
        _count("2025-09-30", 20.0),  # before the year end: never used
        _count("2026-09-30", later),
        _count("2026-12-31", 9_000.0, period_type="Q4"),  # not ended yet
    )
    inputs, meta = dcf.seed(store, "ACME", on="2026-11-20")
    assert inputs["diluted_shares_m"] == used
    note = meta["source"].get("share_basis", "")
    assert ("from 500.0m for 2025-12-31" in note) == (used != 500.0)
    cited = facts.get(store, "ACME", [SHARES]).one(SHARES, "2026-09-30", "Q3")
    assert cited is not None
    assert (meta["source"]["from_facts"]["diluted_shares_m"] == cited.cite) == (used != 500.0)


def test_a_share_count_in_another_unit_or_derived_is_no_split(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    _add(store, _count("2026-06-30", 1.0, kind="derived", period_type="Q2"))
    assert dcf.seed(store, "ACME", on="2026-11-20")[0]["diluted_shares_m"] == 500
    _add(store, _count("2026-09-30", 0.0005))  # stated in millions, stored as units
    with pytest.raises(dcf.DcfError, match="too large for a stock split"):
        dcf.seed(store, "ACME", on="2026-11-20")


def test_a_rebuild_that_moves_the_value_past_twice_is_saved_only_when_allowed(
    store: KernelStore,
) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    before = dcf.new(store, "ACME", on="2026-11-20")
    assert not isinstance(before, dict)
    store.commit()
    _add(store, _count("2026-09-30", 12_500.0))
    seen = dcf.rebuild(store, "ACME", on="2026-11-21", preview=True)
    assert isinstance(seen, dict)
    assert "0.04x" in seen["source"]["value_check"]
    assert "a stock split" in seen["source"]["not_refreshed"][0]
    with pytest.raises(dcf.DcfError, match=r"0\.04x .* not saved"):
        dcf.rebuild(store, "ACME", on="2026-11-21")
    assert len(store.series("dcf:ACME:fcff")) == 1
    row = dcf.rebuild(store, "ACME", on="2026-11-21", allow_jump=True)
    assert not isinstance(row, dict)
    assert row["value"] == pytest.approx(before["value"] / 25, rel=0.05)  # the WACC weights move
    assert "0.04x" in json.loads(row["detail_json"])["source"]["value_check"]


def test_a_bank_rebuild_takes_the_count_after_a_split_under_the_same_value_check(
    store: KernelStore,
) -> None:
    _bank_facts(store, "USD")  # 4,900m shares for FY2025
    _price(store, 16.0)
    dcf.save(store, "ACME", "bank_excess_return", BANK, on="2026-11-01", source={})
    store.commit()
    _add(store, _count("2026-09-30", 49_000.0))
    seen = dcf.rebuild(store, "ACME", on="2026-11-29", preview=True)
    assert isinstance(seen, dict) and seen["inputs"]["shares"] == 49_000
    assert "a stock split" in seen["source"]["not_refreshed"][-1]
    with pytest.raises(dcf.DcfError, match=r"not saved\..* kernel dcf edit, then rebuild; "):
        dcf.rebuild(store, "ACME", on="2026-11-29")
    dcf.edit(store, "ACME", {"shares": "49000"}, on="2026-11-29")  # as the refusal says
    row = dcf.rebuild(store, "ACME", on="2026-11-29")
    assert (
        not isinstance(row, dict) and json.loads(row["detail_json"])["inputs"]["shares"] == 49_000
    )


def test_a_bank_rebuild_from_a_stale_year_is_refused(store: KernelStore) -> None:
    _bank_facts(store, "USD")  # FY2025
    _price(store, 16.0)
    dcf.save(store, "ACME", "bank_excess_return", BANK, on="2026-11-01", source={})
    store.commit()
    assert isinstance(dcf.rebuild(store, "ACME", on="2027-04-05", preview=True), dict)
    with pytest.raises(dcf.DcfError, match="share count on file is for 2025-12-31, 461 days"):
        dcf.rebuild(store, "ACME", on="2027-04-06", preview=True)


@pytest.mark.parametrize(
    ("held", "side", "row"),
    [
        (CASH, "total_debt_m", DEBT),
        (DEBT, "cash_m", CASH),
        ("fin:short_term_investments", "cash_m", CASH),  # investments alone are not the cash
    ],
)
def test_a_missing_balance_side_is_never_zero(
    store: KernelStore, held: str, side: str, row: str
) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    store.ensure_metrics([{"key": held, "family": "financial", "label": held[4:]}])
    store.commit()
    _add(store, _reported(held, "Q3", "2026-09-30", 1e9))
    inputs, meta = dcf.seed(store, "ACME", on="2026-11-20")
    assert side not in inputs and side in meta["source"]["balance_missing"]
    with pytest.raises(dcf.DcfError, match=f"at 2026-09-30 for .*{side} .*{row}"):
        dcf.new(store, "ACME", on="2026-11-20", preview=True)
    given = dict.fromkeys(meta["source"]["balance_missing"], "0")  # the owner says it is zero
    seen = dcf.new(store, "ACME", given, on="2026-11-20", preview=True)
    assert isinstance(seen, dict) and seen["inputs"][side] == 0.0


def test_a_balance_side_reported_as_zero_is_zero(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    _add(store, *(_reported(k, "Q3", "2026-09-30", v) for k, v in ((CASH, 1e9), (DEBT, 0.0))))
    seen = dcf.new(store, "ACME", on="2026-11-20", preview=True)
    assert isinstance(seen, dict)
    assert (seen["inputs"]["cash_m"], seen["inputs"]["total_debt_m"]) == (1_000, 0)
    assert "total_debt_m" in seen["source"]["from_facts"]


def test_a_rebuild_dates_the_balance_side_it_keeps(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)  # debt 3,000m at 2025-12-31
    dcf.new(store, "ACME", on="2026-11-19")
    dcf.refresh(store, "ACME", on="2026-11-19")
    store.commit()
    _add(store, _reported(CASH, "Q3", "2026-09-30", 2.5e9))
    for day in ("2026-11-20", "2026-11-21"):  # the date holds through runs that kept the value
        dcf.rebuild(store, "ACME", on=day)
        store.commit()
        row = dcf.latest(store, "ACME")
        assert row is not None
        detail = json.loads(row["detail_json"])
        assert (detail["inputs"]["cash_m"], detail["inputs"]["total_debt_m"]) == (2_500, 3_000)
        (note,) = detail["source"]["not_refreshed"]
        assert note.startswith("kept total_debt_m from 2025-12-31; no balance row at 2026-09-30")
    dcf.edit(store, "ACME", {"total_debt_m": "2900"}, on="2026-11-22")
    store.commit()
    seen = dcf.rebuild(store, "ACME", on="2026-11-23", preview=True)
    assert isinstance(seen, dict)
    assert "from 2026-11-22 (the run that set it)" in seen["source"]["not_refreshed"][0]
    seen = dcf.rebuild(store, "ACME", {"total_debt_m": "2800"}, on="2026-11-23", preview=True)
    assert isinstance(seen, dict) and seen["source"]["not_refreshed"] == []  # not kept: set now


@pytest.mark.parametrize(
    "part",
    [
        "fin:short_term_debt",
        "fin:long_term_debt_current_excluding_leases",
        "fin:commercial_paper",
    ],
)
def test_the_short_term_part_alone_is_not_the_debt(store: KernelStore, part: str) -> None:
    seedable(store, "ACME", 1, 2_400e6)  # long-term debt 3,000m at 2025-12-31
    dcf.new(store, "ACME", on="2026-11-19")
    store.ensure_metrics([{"key": part, "family": "financial", "label": part[4:]}])
    store.commit()
    _add(store, *(_reported(k, "Q3", "2026-09-30", v) for k, v in ((CASH, 2.5e9), (part, 5e8))))
    with pytest.raises(dcf.DcfError, match=f"at 2026-09-30 for total_debt_m .*{DEBT}"):
        dcf.new(store, "ACME", on="2026-11-20", preview=True)
    seen = dcf.rebuild(store, "ACME", on="2026-11-20", preview=True)
    assert isinstance(seen, dict) and "total_debt_m" in seen["source"]["kept"]
    assert (seen["inputs"]["cash_m"], seen["inputs"]["total_debt_m"]) == (2_500, 3_000)
    (note,) = seen["source"]["not_refreshed"]
    assert note.startswith("kept total_debt_m from 2025-12-31; no balance row at 2026-09-30")
    # Long-term debt last reported as zero: the short-term part is all of the debt.
    _add(store, _reported(DEBT, "Q2", "2026-06-30", 0.0))
    seen = dcf.rebuild(store, "ACME", on="2026-11-20", preview=True)
    assert isinstance(seen, dict) and seen["source"]["not_refreshed"] == []
    assert seen["inputs"]["total_debt_m"] == 500


# --- stock compensation, dollar capex and assumed seed inputs ---------------------------------

OPERATING, SBC = "fin:operating_income", "fin:stock_based_compensation"


@pytest.mark.parametrize(
    ("margin", "gaap", "rate", "twice"),
    [
        (0.290, 0.287, 0.10, True),  # on the GAAP margin
        (0.420, 0.514, 0.118, True),  # well below it: 59.2% before stock compensation
        (0.592, 0.514, 0.118, False),
        (0.212, 0.200, 0.012, False),  # a small rate, correctly added back
        (0.200, 0.200, 0.012, True),
        (0.200, 0.200, 0.010, False),  # too small to matter
    ],
)
def test_a_margin_not_clear_of_gaap_charges_stock_compensation_twice(
    margin: float, gaap: float, rate: float, twice: bool
) -> None:
    assert dcf.charges_sbc_twice(margin, gaap, rate) == twice


def _sbc_check(done: dict[str, Any] | sqlite3.Row) -> list[str]:
    detail = done if isinstance(done, dict) else json.loads(done["detail_json"])
    return detail["source"]["sbc_check"]


def test_every_way_to_set_a_run_checks_its_stock_compensation_basis(
    store: KernelStore, tmp_path: Path
) -> None:
    seedable(store, "ACME", 1, 2_400e6)  # GAAP 20%, stock compensation 5%
    assert _sbc_check(dcf.new(store, "ACME", on="2026-11-20", preview=True)) == []
    low = {"near_op_margin": "0.12"}
    for preview in (True, False):
        (said,) = _sbc_check(dcf.new(store, "ACME", low, on="2026-11-20", preview=preview))
        assert "12.0% is not clear of the GAAP operating margin 20.0% [f:" in said
        assert "charged twice" in said and "(reported: 25.0%)" in said
    for preview in (True, False):
        (said,) = _sbc_check(
            dcf.edit(store, "ACME", {"near_sbc_pct": "0"}, on="2026-11-21", preview=preview)
        )
        assert "kept at 0.0% but the year reports 5.0%" in said
    saved = dcf.edit(store, "ACME", {"near_sbc_pct": "0.05"}, on="2026-11-22")
    assert not isinstance(saved, dict)
    (said,) = _sbc_check(dcf.edit(store, "ACME", {"exit_multiple": "11.0"}, on="2026-11-23"))
    assert "charged twice" in said
    assert _sbc_check(dcf.rebuild(store, "ACME", on="2026-11-24", preview=True)) == [said]
    fixed = dcf.edit(store, "ACME", {"near_op_margin": "0.25"}, on="2026-11-24")
    assert _sbc_check(fixed) == []


def test_a_margin_with_no_reported_basis_says_it_is_not_checked(store: KernelStore) -> None:
    dcf.save(store, "ACME", "fcff", FCFF, on="2026-11-01", source={})
    rate, margin = _sbc_check(dcf.edit(store, "ACME", {}, on="2026-11-02", preview=True))
    assert rate == "near_sbc_pct 2.0% is not checked: no reported stock compensation is on file"
    assert "not checked" in margin and "no reported operating margin" in margin
    zero = dcf.edit(store, "ACME", {"near_sbc_pct": "0"}, on="2026-11-02", preview=True)
    assert "near_sbc_pct 0.0% is not checked" in _sbc_check(zero)[0]  # never a clean pass


def test_a_proposal_shows_a_stale_rate_but_only_a_gaap_margin_blocks_it(
    store: KernelStore,
) -> None:
    cite = _fcff(store)  # the run subtracts 2%; the year reports 5%
    got, _ = _propose(store, assumption_answer(cite))
    assert "kept at 2.0% but the year reports 5.0%" in got["sbc_check"][0]
    assert got["record_issues"] == []  # the pass cannot set the rate
    got, _ = _propose(store, assumption_answer(cite, near_term_op_margin=0.10))
    assert "charged twice" in " ".join(got["record_issues"])


def _next_year(store: KernelStore, *rows: dict[str, Any]) -> None:
    """Fiscal 2026 with revenue, shares and a balance sheet, and only ``rows`` besides."""
    end = "2026-12-31"
    _add(
        store,
        _reported(REVENUE, "FY", end, 15e9),
        _reported(SHARES, "FY", end, 500e6) | {"unit": "shares"},
        _reported(CASH, "FY", end, 2e9),
        _reported(DEBT, "FY", end, 3e9),
        *rows,
    )


def test_a_rebuild_scales_first_year_capex_with_base_revenue(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)  # FY2025 revenue 12,000m
    dcf.new(store, "ACME", {"capex_y1_m": "480"}, on="2026-11-20")
    same = dcf.rebuild(store, "ACME", on="2026-11-21", preview=True)
    assert isinstance(same, dict) and same["inputs"]["capex_y1_m"] == 480
    assert "capex_y1_m" in same["source"]["kept"]
    _next_year(store)
    moved = dcf.rebuild(store, "ACME", on="2027-02-20")
    assert not isinstance(moved, dict)
    detail = json.loads(moved["detail_json"])
    assert detail["inputs"]["capex_y1_m"] == pytest.approx(600)
    assert detail["source"]["refreshed"]["capex_y1_m"] == (
        "scaled from 480m to 600m with base revenue (12,000m to 15,000m)"
    )
    assert "capex_y1_m" not in detail["source"]["kept"]
    again = dcf.rebuild(store, "ACME", on="2027-02-21", preview=True)  # never scaled twice
    assert isinstance(again, dict) and again["inputs"]["capex_y1_m"] == pytest.approx(600)
    owner = dcf.rebuild(store, "ACME", {"capex_y1_m": "700"}, on="2027-02-21", preview=True)
    assert isinstance(owner, dict) and owner["inputs"]["capex_y1_m"] == 700
    assert "capex_y1_m" not in owner["source"]["refreshed"]


def test_a_rebuild_scales_capex_an_earlier_rebuild_left_behind(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    first = dcf.new(store, "ACME", on="2026-11-20")  # capex 720m on 12,000m
    assert not isinstance(first, dict)
    _next_year(store)
    old = {**json.loads(first["detail_json"])["inputs"], "seg:Total company:base": 15_000.0}
    source = {"kind": "full_refresh", "from_run": f"[s:{first['id']}]", "refreshed": {"price": ""}}
    dcf.save(store, "ACME", "fcff", old, on="2027-02-20", source=source)
    seen = dcf.rebuild(store, "ACME", on="2027-02-21", preview=True)
    assert isinstance(seen, dict) and seen["inputs"]["capex_y1_m"] == pytest.approx(900)


def test_a_seed_names_each_assumed_rate_until_the_owner_sets_it(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    _next_year(store)
    seen = dcf.new(store, "ACME", on="2027-02-20", preview=True)
    assert isinstance(seen, dict)
    gaps = seen["source"]["missing_facts"]
    assert set(gaps) == {
        "near_op_margin",
        "terminal_op_margin",
        "near_sbc_pct",
        "terminal_sbc_pct",
        "da_ratio",
        "capex_y1_m",
    }
    assert gaps["near_op_margin"] == (
        "assumed at 15.0% of revenue: missing fact fin:operating_income for 2026-12-31"
    )
    assert gaps["terminal_op_margin"] == gaps["near_op_margin"]
    assert gaps["near_sbc_pct"].startswith("assumed at 0.0%")
    assert gaps["terminal_sbc_pct"] == gaps["near_sbc_pct"]
    given = {"near_op_margin": "0.3", "near_sbc_pct": "0.05"}
    row = dcf.new(store, "ACME", given, on="2027-02-20")
    assert not isinstance(row, dict)
    left = json.loads(row["detail_json"])["source"]["missing_facts"]
    assert set(left) == {"terminal_op_margin", "terminal_sbc_pct", "da_ratio", "capex_y1_m"}


def _quarters(key: str, ends: tuple[str, ...], *millions: float) -> list[dict[str, Any]]:
    return [
        _reported(key, f"Q{(int(end[5:7]) + 2) // 3}", end, m * 1e6)
        for end, m in zip(ends, millions, strict=True)
    ]


def _gaps(done: dict[str, Any] | sqlite3.Row) -> dict[str, str]:
    detail = done if isinstance(done, dict) else json.loads(done["detail_json"])
    return detail["source"].get("missing_facts", {})


def test_a_rebuild_names_each_input_with_no_annual_figure(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    dcf.new(store, "ACME", {"near_op_margin": "0.18"}, on="2026-11-20")
    assert _gaps(dcf.rebuild(store, "ACME", on="2026-11-21", preview=True)) == {}
    year = ("2026-03-31", "2026-06-30", "2026-09-30", "2026-12-31")
    _next_year(store, *_quarters("fin:depreciation_and_amortization", year, 150, 150, 150, 300))
    seen = dcf.rebuild(store, "ACME", {"near_sbc_pct": "0.05"}, on="2027-02-20", preview=True)
    assert isinstance(seen, dict)
    gaps = _gaps(seen)
    assert set(gaps) == {
        "near_op_margin",
        "terminal_op_margin",
        "terminal_sbc_pct",
        "da_ratio",
        "capex_y1_m",
    }  # near_sbc_pct is set now; terminal_sbc_pct still rests on no annual figure
    assert gaps["near_op_margin"] == (  # the run's margin, not the 15% a seed assumes
        "18.0% rests on no annual figure: missing fact fin:operating_income for 2026-12-31"
    )
    assert gaps["capex_y1_m"].startswith("900m rests on no annual figure")  # scaled from 720m
    assert seen["inputs"]["da_ratio"] == pytest.approx(0.05)
    assert gaps["da_ratio"].startswith("taken from the year to 2026-12-31 (four quarters)")
    assert seen["source"]["not_refreshed"] == [f"{k} {why}" for k, why in gaps.items()]
    bare = {k: v for k, v in seen["inputs"].items() if k != "near_sbc_pct"}  # an optional input
    dcf.save(store, "ACME", "fcff", bare, on="2027-02-20", source={})
    unset = _gaps(dcf.rebuild(store, "ACME", on="2027-02-21", preview=True))
    assert unset["near_sbc_pct"].startswith("0.0% rests on no annual figure")


def test_every_later_run_keeps_the_missing_facts_until_a_value_is_set(
    store: KernelStore, tmp_path: Path
) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    _next_year(store)
    first = _gaps(dcf.new(store, "ACME", on="2027-02-20"))
    assert len(first) == 6
    growth = {"seg:Total company:near": "0.1"}
    for preview in (True, False):
        assert _gaps(dcf.edit(store, "ACME", growth, on="2027-02-21", preview=preview)) == first
    refreshed = dcf.refresh(store, "ACME", on="2027-02-22")
    assert _gaps(refreshed) == first
    assert _gaps(dcf.edit(store, "ACME", {"exit_multiple": "11.0"}, on="2027-02-23")) == first
    rates = {"risk_free_rate": 0.04, "equity_risk_premium": 0.05, "tax_rate": 0.25}
    dcf.set_shared(store, rates, on="2027-02-24")
    (line,) = dcf.reprice_all(store, on="2027-02-24", save_runs=True)
    repriced = dcf.latest(store, "ACME")
    assert repriced is not None and line["run"] == f"[s:{repriced['id']}]"
    assert _gaps(repriced) == first
    left = _gaps(dcf.edit(store, "ACME", {"near_op_margin": "0.3"}, on="2027-02-25"))
    assert left == {k: why for k, why in first.items() if k != "near_op_margin"}


def test_a_rebuild_keeps_assumed_seed_gaps_when_facts_arrive_later(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    _next_year(store)
    seeded = dcf.new(store, "ACME", on="2027-02-20")
    assert not isinstance(seeded, dict)
    _add(
        store,
        _reported(OPERATING, "FY", "2026-12-31", 6e9),
        _reported("fin:capital_expenditure", "FY", "2026-12-31", -900e6),
    )
    rebuilt = dcf.rebuild(store, "ACME", on="2027-02-21", preview=True)
    assert isinstance(rebuilt, dict)
    gaps = _gaps(rebuilt)
    for key in ("near_op_margin", "terminal_op_margin", "capex_y1_m"):
        assert key in gaps
        assert "is still the seed's assumed value" in gaps[key]
        assert "now on file" in gaps[key]
        assert "[f:" in gaps[key]
        assert any(n.startswith(f"{key} ") for n in rebuilt["source"]["not_refreshed"])
    cleared = dcf.rebuild(
        store,
        "ACME",
        {"near_op_margin": "0.4", "terminal_op_margin": "0.35", "capex_y1_m": "900"},
        on="2027-02-21",
        preview=True,
    )
    assert isinstance(cleared, dict)
    for key in ("near_op_margin", "terminal_op_margin", "capex_y1_m"):
        assert key not in _gaps(cleared)


def test_a_seed_adds_up_four_quarters_when_the_annual_figure_is_missing(
    store: KernelStore,
) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    year = ("2026-03-31", "2026-06-30", "2026-09-30", "2026-12-31")
    _next_year(
        store,
        *_quarters(OPERATING, year, 700, 700, 800, 800),
        *_quarters(SBC, year[:3], 200, 200, 200),  # three quarters are not a year
    )
    inputs, meta = dcf.seed(store, "ACME", on="2027-02-20")
    assert inputs["near_op_margin"] == pytest.approx(0.2) and inputs["near_sbc_pct"] == 0
    gaps, cites = meta["source"]["missing_facts"], meta["source"]["from_facts"]
    assert gaps["near_op_margin"].startswith("taken from the year to 2026-12-31 (four quarters)")
    assert gaps["near_sbc_pct"].startswith("assumed at 0.0%")
    assert (
        len(cites["near_op_margin"].split()) == 5
        and "near_op_margin" not in (meta["source"]["assumed"])
    )


def test_a_trailing_year_stands_in_when_the_fiscal_year_has_a_hole(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    trailing = ("2026-06-30", "2026-09-30", "2026-12-31", "2027-03-31")
    _next_year(
        store,
        *_quarters(SBC, trailing, 200, 200, 200, 400),  # no first quarter of 2026
        *_quarters(REVENUE, trailing, 4_000, 4_000, 4_000, 8_000),
    )
    _add(store, *(_reported(k, "Q1", "2027-03-31", v) for k, v in ((CASH, 2e9), (DEBT, 3e9))))
    inputs, meta = dcf.seed(store, "ACME", on="2027-05-20")
    assert inputs["near_sbc_pct"] == pytest.approx(0.05)  # 1,000 over 20,000
    assert "the year to 2027-03-31" in meta["source"]["missing_facts"]["near_sbc_pct"]


def test_the_cli_saves_the_reviewed_proposal_file(store: KernelStore, tmp_path: Path) -> None:
    cite = _fcff(store)
    got, _ = _propose(store, assumption_answer(cite))
    store.commit()
    path = tmp_path / "proposal.json"
    path.write_text(json.dumps(got), encoding="utf-8")
    argv = ["dcf", "assume", "--db", str(tmp_path / "k.db"), "--ticker", "ACME", "--save"]
    assert cli.main([*argv, "--as-of", "2026-11-29"]) == 2  # no --path
    assert cli.main([*argv, "--path", str(path), "--as-of", "2026-11-29"]) == 0
    (row,) = store.series("dcf:ACME:fcff", latest_only=True)
    assert json.loads(row["detail_json"])["source"]["assumption_pass"]["prose"]["reasoning"]


def test_the_loop_rebuilds_a_model_once_after_a_new_print_and_flags_the_rest(
    store: KernelStore,
) -> None:
    store.begin()
    store.insert_rows("issuers", [{"id": 2, "ticker": "BETA", "list_type": "portfolio"}])
    store.insert_rows("metrics", [{"key": "fin:revenue", "family": "financial", "label": "rev"}])
    for n in (1, 2):  # one quarter, filed on 2026-11-05
        store.insert_rows(
            "documents",
            [{"id": n, "issuer_id": n, "kind": "sec_earnings_filing", "source": "sec_edgar",
              "period_end": "2026-09-30", "filed_at": "2026-11-05T21:00:00+00:00"}],
        )  # fmt: skip
        store.insert_rows(
            "facts",
            [{"issuer_id": n, "metric_key": "fin:revenue", "period_end": "2026-09-30",
              "period_type": "Q3", "dims_json": "{}", "value": 1e9, "unit": "USD",
              "raw_value_text": "1", "kind": "reported", "document_id": n,
              "extractor": "kernel.extract.test", "status": "admitted"}],
        )  # fmt: skip
    store.commit()
    old = {"inputs_as_of": "2026-08-01"}
    dcf.save(store, "ACME", "platform_fcfe", PLATFORM, on="2026-08-01", source=old)
    dcf.save(store, "BETA", "legacy_value", {"value_per_share": 5.0}, on="2026-08-01", source=old)
    store.commit()
    _price(store, PLATFORM["price"] * 1.05)
    day = dt.date(2026, 11, 29)
    first = loop.dcf_after_print(store, ["ACME", "BETA"], day)
    assert first["rebuilt"] == {} and first["current"] == 0  # neither is saved over
    assert "owner-entered" in first["needs_review"]["ACME"]
    assert "no model to rebuild" in first["needs_review"]["BETA"]
    assert not store.in_transaction
    assert loop.dcf_after_print(store, ["ACME", "BETA"], day) == first  # a rerun is unchanged
    manual = dcf.rebuild(store, "ACME", on=day.isoformat())  # the owner's own rebuild settles it
    store.commit()
    again = loop.dcf_after_print(store, ["ACME", "BETA"], day)
    assert again["current"] == 1 and list(again["needs_review"]) == ["BETA"]
    latest = dcf.latest(store, "ACME")
    assert latest is not None and latest["id"] == manual["id"]


def _reported(key: str, period_type: str, end: str, value: float) -> dict[str, Any]:
    return {
        "issuer_id": 1,
        "metric_key": key,
        "period_end": end,
        "period_type": period_type,
        "dims_json": "{}",
        "value": value,
        "unit": "USD",
        "kind": "reported",
        "document_id": 1,
        "status": "admitted",
    }


def _statement(key: str, made: str, target: str, low: float, quote: str) -> dict[str, Any]:
    bounds = {"comparator": "range", "low": low, "high": low + 5e9, "span": "year"}
    return {
        "issuer_id": 1,
        "metric_key": f"claim:{key}",
        "period_end": target,
        "dims_json": json.dumps({"made": made, "span": "year"}),
        "value": low,
        "text_value": json.dumps(bounds),
        "unit": "USD",
        "excerpt": quote,
        "speaker": "Jane Roe",
        "kind": "management_claim",
        "document_id": 1,
        "extractor": "kernel.commitments",
        "captured_at": f"{made}T00:00:00+00:00",
        "status": "admitted",
    }


def test_the_assumption_pass_sees_recent_spending_whatever_the_history_length(
    store: KernelStore,
) -> None:
    """Revenue's long history pushed capital spending out of a 30-line cut, so the pass proposed
    a first year far below the spending already reported in six months."""
    _fcff(store)
    long = [
        _reported(key, "FY", f"{year}-12-31", 1e9 * (year - 1990))
        for key in ("fin:operating_income", "fin:stock_based_compensation", "fin:revenue")
        for year in range(2000, 2024)
    ]
    newer = [
        _reported("fin:capital_expenditure", "FY", "2024-12-31", -21.2e9),
        _reported("fin:capital_expenditure", "Q2", "2025-06-30", -7.7e9),  # inside FY2025
        _reported("fin:capital_expenditure", "Q2", "2026-06-30", -30.8e9),
        _reported("fin:capital_expenditure", "6M", "2026-06-30", -59.3e9),
    ]
    guided = _statement(
        "fin:capital_expenditure", "2026-06-30", "2026-12-31", 90e9, "$90 to $95 bn"
    )
    past = _statement("fin:capital_expenditure", "2024-12-31", "2025-12-31", 50e9, "$50 to $55 bn")
    carried = guided | {
        "metric_key": "claim:fin:revenue",
        "dims_json": json.dumps({"made": "2026-06-30", "legacy": 7}),
        "value": 73.0,
        "text_value": json.dumps({"comparator": "ge", "low": 73.0, "legacy": {"outcome": None}}),
        "extractor": None,
    }
    store.begin()
    store.ensure_metrics(
        [
            {"key": f"claim:{key}", "family": "kpi", "label": key}
            for key in ("fin:capital_expenditure", "fin:revenue")
        ]
    )
    store.insert_rows("facts", [*long, *newer])
    ids = {
        name: store.insert_one("facts", row)
        for name, row in (("guided", guided), ("past", past), ("carried", carried))
    }
    store.commit()

    got, seen = _propose(store, assumption_answer(revenue_cite(store)))
    assert got["preview"]["base"] > 0
    lines = seen[0].splitlines()
    for key in dcf_assume.HISTORY:  # no metric is dropped, and none shows its old years
        years = [line for line in lines if line.startswith(f"{key} FY ")]
        assert years and len(years) <= dcf_assume.HISTORY_YEARS
        assert max(years).startswith(f"{key} FY 2025-12-31")
    spending = [line for line in lines if line.startswith("fin:capital_expenditure ")]
    assert [
        line.split(" USD")[0].removeprefix("fin:capital_expenditure ") for line in spending
    ] == [
        "FY 2024-12-31: -21,200,000,000",
        "FY 2025-12-31: -600,000,000",
        "6M 2026-06-30: -59,300,000,000",
        "Q2 2026-06-30: -30,800,000,000",
    ]
    (said,) = [line for line in lines if line.startswith("management statement")]
    assert "range 90,000,000,000 to 95,000,000,000 USD" in said and "Jane Roe" in said
    assert f'[f:{ids["guided"]}] "$90 to $95 bn"' in said


def test_the_assumption_pass_states_a_metric_with_no_figure(store: KernelStore) -> None:
    dcf.save(store, "ACME", "fcff", FCFF, on="2026-11-01", source={})
    store.commit()
    _, seen = _propose(store, assumption_answer(""))
    assert "fin:capital_expenditure: no reported figure on file" in seen[0]


def test_finance_leases_added_to_debt_only_when_not_bundled_and_ifrs_capex_ladders_extract(
    store: KernelStore,
) -> None:
    """M-56, M-57, M-58: finance leases add to total_debt_m when debt tag excludes leases,
    never double-count LongTermDebtAndCapitalLeaseObligations, and new capex/IFRS rungs extract."""
    from kernel import extract

    # M-56 & M-57: extract.companyfacts_rows extracts new US-GAAP capex & IFRS investment/debt rungs
    cf_payload = {
        "facts": {
            "us-gaap": {
                "PaymentsToDevelopSoftware": {
                    "units": {
                        "USD": [
                            {
                                "start": "2025-01-01",
                                "end": "2025-12-31",
                                "val": 420e6,
                                "form": "10-K",
                                "filed": "2026-02-20",
                                "accn": "0001-26-000001",
                            }
                        ]
                    }
                }
            },
            "ifrs-full": {
                "OtherCurrentFinancialAssets": {
                    "units": {
                        "EUR": [
                            {
                                "end": "2025-12-31",
                                "val": 800e6,
                                "form": "20-F",
                                "filed": "2026-03-01",
                                "accn": "0001-26-000002",
                            }
                        ]
                    }
                },
                "ShorttermBorrowings": {
                    "units": {
                        "EUR": [
                            {
                                "end": "2025-12-31",
                                "val": 300e6,
                                "form": "20-F",
                                "filed": "2026-03-01",
                                "accn": "0001-26-000002",
                            }
                        ]
                    }
                },
            },
        }
    }
    rows = extract.companyfacts_rows(
        cf_payload, issuer_id=1, document_id=1, captured_at="2026-03-02", stated_fye_month=12
    )
    by_metric = {r["metric_key"]: r["value"] for r in rows}
    assert by_metric["fin:capital_expenditure"] == pytest.approx(-420e6)
    assert by_metric["fin:short_term_investments"] == pytest.approx(800e6)
    assert by_metric["fin:short_term_debt"] == pytest.approx(300e6)

    # M-58 case 1: LongTermDebtNoncurrent (no leases bundled) + FinanceLeaseLiability -> summed
    seedable(store, "ACME", 1, 2_400e6)
    store.begin()
    store.ensure_metrics(
        [
            {"key": "fin:finance_lease_liability", "family": "financial", "label": "fin lease"},
        ]
    )
    old_debt = store.conn.execute(
        "SELECT id FROM facts WHERE issuer_id = 1 AND metric_key = 'fin:long_term_debt' "
        "AND status = 'admitted'"
    ).fetchone()
    assert old_debt is not None
    store.supersede_fact(int(old_debt["id"]), "test_replace")
    lt_id = store.insert_one(
        "facts",
        _reported("fin:long_term_debt", "Q4", "2025-12-31", 3_000e6)
        | {"raw_label": "us-gaap:LongTermDebtNoncurrent", "supersedes_id": int(old_debt["id"])},
    )
    store.insert_one(
        "facts",
        _reported("fin:finance_lease_liability", "Q4", "2025-12-31", 1_500e6)
        | {"raw_label": "us-gaap:FinanceLeaseLiability"},
    )
    store.commit()
    inputs, _ = dcf.seed(store, "ACME", on="2026-12-01")
    # seedable debt is 3,000m + 1,500m finance leases = 4,500m
    assert inputs["total_debt_m"] == pytest.approx(4_500.0)

    # M-58 case 2: LongTermDebtAndCapitalLeaseObligations already bundles leases -> no double-count
    store.begin()
    store.supersede_fact(lt_id, "test_replace_bundled")
    store.insert_one(
        "facts",
        _reported("fin:long_term_debt", "Q4", "2025-12-31", 3_000e6)
        | {"raw_label": "us-gaap:LongTermDebtAndCapitalLeaseObligations", "supersedes_id": lt_id},
    )
    store.commit()
    inputs_bundled, _ = dcf.seed(store, "ACME", on="2026-12-01")
    assert inputs_bundled["total_debt_m"] == pytest.approx(3_000.0)


@pytest.mark.usefixtures("semiannual_issuer")
def test_non_usd_quote_dcf_seed_quarterly_share_fallback_and_fx_consensus(
    tmp_path: Path,
) -> None:
    """M-60: 9999.HK (USD reporting, HKD quote) seeds via stored USD/HKD FX and quarterly diluted
    shares fallback (never hardcoding 1.0 when FX is missing), and foreign DCF rebuild checks
    consensus after FX conversion."""
    store = KernelStore.create(tmp_path / "m60.db")
    store.begin()
    iid = store.ensure_issuer("9999.HK")
    store.ensure_metrics(
        [
            {"key": k, "family": "financial", "label": k[4:]}
            for k in (
                "fin:revenue",
                "fin:operating_income",
                "fin:weighted_avg_shares_diluted",
                "fin:cash_and_equivalents",
                "fin:long_term_debt",
            )
        ]
    )
    for k, pt, end, val, unit in (
        ("fin:revenue", "FY", "2025-12-31", 1_000e6, "USD"),
        ("fin:operating_income", "FY", "2025-12-31", 200e6, "USD"),
        ("fin:weighted_avg_shares_diluted", "6M", "2026-06-30", 2_000e6, "shares"),
        ("fin:cash_and_equivalents", "Q4", "2025-12-31", 500e6, "USD"),
        ("fin:long_term_debt", "Q4", "2025-12-31", 100e6, "USD"),
    ):
        store.insert_one(
            "facts",
            {
                "issuer_id": iid,
                "metric_key": k,
                "period_end": end,
                "period_type": pt,
                "dims_json": "{}",
                "value": val,
                "unit": unit,
                "currency": "USD" if unit == "USD" else None,
                "kind": "reported",
                "status": "admitted",
                "captured_at": "2026-08-01",
            },
        )
    store.add_series(
        [
            {
                "series_key": "price:9999.HK",
                "ticker": "9999.HK",
                "kind": "price",
                "observed_on": "2026-12-01",
                "value": 15.6,
                "unit": "per_share",
                "currency": "HKD",
                "publisher": "yahoo",
                "detail_json": None,
                "captured_at": "2026-12-01T00:00:00Z",
                "supersedes_id": None,
            }
        ]
    )
    store.commit()
    # Without FX rate stored, seed refuses cleanly (never assumes 1.0)
    with pytest.raises(dcf.DcfError, match="no stored USDHKD rate"):
        dcf.seed(store, "9999.HK", on="2026-12-01")

    # Add HKD/USD FX rate (1 HKD = 0.1282 USD -> 1 USD = ~7.80 HKD)
    store.begin()
    store.add_series(
        [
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
            }
        ]
    )
    store.commit()
    inputs, meta = dcf.seed(store, "9999.HK", on="2026-12-01")
    assert inputs["fx_to_usd"] == pytest.approx(7.8, rel=1e-4)
    assert inputs["diluted_shares_m"] == pytest.approx(2_000.0)
    assert "6M 2026-06-30" in meta["source"]["missing_facts"]["diluted_shares_m"]
    saved = dcf.new(store, "9999.HK", on="2026-12-01")
    assert not isinstance(saved, dict) and saved["currency"] == "HKD"
    store.close()


HONG_KONG = "9999.HK"  # reports in USD, trades in HKD


def _in_hkd(store: KernelStore) -> sqlite3.Row:
    seedable(store, HONG_KONG, 2, 2_400e6)
    price = series_row(f"price:{HONG_KONG}", 90.0, "2026-11-01", "price") | {"currency": "HKD"}
    rate = series_row("fx:HKDUSD", 0.125, "2026-11-01", "fx") | {"ticker": "FX"}
    store.add_series([price, rate])
    made = dcf.save(
        store, HONG_KONG, "fcff", FCFF, on="2026-11-01", source={"quote_currency": "HKD"}
    )  # fmt: skip
    dcf.set_shared(
        store,
        {"risk_free_rate": 0.045, "equity_risk_premium": 0.05, "tax_rate": 0.21},
        on="2026-11-02",
    )
    return made


def _reprice_all(store: KernelStore, on: str) -> None:
    assert [r["status"] for r in dcf.reprice_all(store, on=on, save_runs=True)] == ["saved"]


def _edit(store: KernelStore, on: str) -> None:
    dcf.edit(store, HONG_KONG, {"beta": "1.4"}, on=on)


def _refresh(store: KernelStore, on: str) -> None:
    dcf.refresh(store, HONG_KONG, on=on)


def _rebuild(store: KernelStore, on: str) -> None:
    dcf.rebuild(store, HONG_KONG, on=on, allow_jump=True)


@pytest.mark.parametrize("act", [_edit, _refresh, _rebuild, _reprice_all])
def test_every_later_run_keeps_the_quote_currency(
    store: KernelStore, act: Callable[[KernelStore, str], None]
) -> None:
    first = _in_hkd(store)
    act(store, "2026-11-03")
    last = dcf.latest(store, HONG_KONG)
    assert last is not None and last["id"] != first["id"]
    assert last["currency"] == "HKD"
    assert dcf.detail_of(last)["source"]["quote_currency"] == "HKD"


def test_a_run_that_lost_its_currency_gets_it_from_the_price_it_cites(store: KernelStore) -> None:
    _in_hkd(store)
    lost = dcf.save(store, HONG_KONG, "fcff", {**FCFF, "beta": 1.5}, on="2026-11-02", source={})
    assert lost["currency"] == "USD"
    assert dcf.refresh(store, HONG_KONG, on="2026-11-03")["currency"] == "HKD"


def test_financial_lender_rebuild_refreshes_actuals_and_new_guards_fcff(
    store: KernelStore,
) -> None:
    """M-73: platform_fcfe / lender engines refresh reported equity & shares on rebuild while
    keeping owner assumptions untouched, and dcf.new() guards credit/financial issuers from
    blind FCFF seeding."""
    # Guard in dcf.new() for known credit/financial issuers (e.g. JPM, NU, SOFI)
    with pytest.raises(dcf.DcfError, match="credit/financial issuer"):
        dcf.new(store, "JPM", on="2026-12-01")

    # platform_fcfe rebuild refreshes eq0 and shares while keeping owner ROE/ARPAC assumptions
    store.begin()
    store.ensure_metrics(
        [
            {"key": "fin:total_stockholders_equity", "family": "financial", "label": "equity"},
            {"key": "fin:weighted_avg_shares_diluted", "family": "financial", "label": "shares"},
        ]
    )
    store.insert_one(
        "facts",
        _reported("fin:total_stockholders_equity", "Q3", "2026-09-30", 8_500e6)
        | {"document_id": None},
    )
    store.insert_one(
        "facts",
        _reported("fin:weighted_avg_shares_diluted", "Q3", "2026-09-30", 4_900e6)
        | {"unit": "shares", "currency": None, "document_id": None},
    )
    store.commit()
    dcf.save(
        store,
        "ACME",
        "platform_fcfe",
        PLATFORM,
        on="2026-08-01",
        source={"inputs_as_of": "2026-08-01"},
    )
    store.commit()
    _price(store, PLATFORM["price"] * 1.02)
    rebuilt = dcf.rebuild(store, "ACME", on="2026-11-29", preview=True)
    assert isinstance(rebuilt, dict)
    assert rebuilt["inputs"]["eq0"] == pytest.approx(8_500.0)
    assert rebuilt["inputs"]["shares"] == pytest.approx(4_900.0)
    assert rebuilt["inputs"]["terminal_roe"] == PLATFORM["terminal_roe"]
    assert "eq0" in rebuilt["source"]["refreshed"] and "shares" in rebuilt["source"]["refreshed"]
