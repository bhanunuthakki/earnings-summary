"""DCF edges against legacy: the assumption pass keeps legacy's prose and per-driver records
(gated, stored with the saved run), and a full rebuild works on every engine, refreshing what
legacy's builders re-read after a print and naming every input it keeps. Synthetic data only."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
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
        "exit_basis": "EV/EBIT", "exit_multiple": 16.0, "terminal_growth_g": 0.03,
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
    answer = assumption_answer(cite, reasoning="Margins reach 30% by the terminal year.")
    got, seen = _propose(store, answer)
    assert "assumption_records" in seen[0] and "consensus_comparison" in seen[0]
    assert got["changes"]["near_op_margin"] == "0.22" and got["record_issues"] == []
    assert got["why"]["near_op_margin"]["anchor"].endswith(f"{cite}.")
    assert set(got["why"]) == {"seg:Core:near", "seg:New:near", "near_op_margin",
                               "terminal_op_margin", "exit_multiple"}  # fmt: skip
    assert set(got["prose"]) == {"narrative", "consensus_comparison"}
    assert got["withheld"]["reasoning"][0]["reason"] == "uncited_figure"  # the gate held it
    assert len(store.series("dcf:ACME:fcff")) == 1  # a preview stores no run

    row = dcf_assume.save(store, "ACME", got, on="2026-11-29")
    store.commit()
    detail = json.loads(row["detail_json"])
    kept = detail["source"]["assumption_pass"]
    assert detail["inputs"]["near_op_margin"] == 0.22 and detail["source"]["kind"] == "owner_edit"
    assert kept["prose"]["narrative"] == answer["narrative"]
    assert kept["why"]["exit_multiple"]["counter_argument"].startswith("Competition")
    assert kept["model"] == "test" and len(kept["prompt_sha256"]) == 64
    assert answer["reasoning"] not in row["detail_json"]  # withheld: only its failures stay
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
