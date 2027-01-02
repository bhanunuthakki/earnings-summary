"""The basis of an FCFF margin: before or after stock compensation, stated in the run, charged
once, audited, and corrected only by the owner. Synthetic data."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from kernel import __main__ as cli
from kernel import dcf, dcf_assume, extract, llm, reader
from kernel.store import KernelStore
from kernel.tests.dcf_synthetic import BANK, FCFF
from kernel.tests.test_dcf_edges import DRIVERS, assumption_answer, assumption_record
from kernel.tests.test_k7 import seedable, series_row

ON = "2026-11-20"
QUARTERS = (("Q4", "2025-12-31"), ("Q1", "2026-03-31"), ("Q2", "2026-06-30"), ("Q3", "2026-09-30"))
AMORTIZATION = "fin:amortization_of_intangible_assets"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    kernel.commit()
    yield kernel
    kernel.close()


def _facts(store: KernelStore, figures: dict[str, float], periods: Any, issuer: int = 1) -> None:
    """Reported flows in millions, the same in each period."""
    store.begin()
    store.ensure_metrics([{"key": k, "family": "financial", "label": k[4:]} for k in figures])
    rows: list[dict[str, Any]] = [
        {
            "issuer_id": issuer,
            "metric_key": key,
            "period_end": end,
            "period_type": kind,
            "dims_json": "{}",
            "value": value * 1e6,
            "unit": "USD",
            "kind": "reported",
            "document_id": issuer,
            "status": "admitted",
        }
        for key, value in figures.items()
        for kind, end in periods
    ]
    store.insert_rows("facts", rows)
    store.commit()


def _company(store: KernelStore, ticker: str, issuer: int, *lacks: str) -> None:
    """A company with a 20% GAAP margin and 5% stock compensation, less the figures it lacks."""
    store.begin()
    if issuer != 1:
        store.insert_rows("issuers", [{"id": issuer, "ticker": ticker}])
    filed = {"kind": "sec_annual_report", "source": "sec_edgar"}
    store.insert_rows("documents", [{"id": issuer, "issuer_id": issuer, **filed}])
    store.commit()
    figures: dict[str, float] = {"fin:revenue": 12_000, "fin:operating_income": 2_400}
    figures |= {"fin:stock_based_compensation": 600, "fin:depreciation_and_amortization": 480}
    held = {k: v for k, v in figures.items() if k[4:] not in lacks}
    _facts(store, held, [("FY", "2025-12-31")], issuer)


def _legacy(store: KernelStore, ticker: str = "ACME", **inputs: Any) -> sqlite3.Row:
    """A run stored before the basis was an input."""
    source = {"kind": "legacy_dcf_run", "inputs_as_of": "2026-06-30"}
    return dcf.save(store, ticker, "fcff", {**FCFF, **inputs}, on="2026-11-01", source=source)


def _source(done: dict[str, Any] | sqlite3.Row) -> dict[str, Any]:
    return done["source"] if isinstance(done, dict) else json.loads(done["detail_json"])["source"]


def _inputs(row: dict[str, Any] | sqlite3.Row) -> dict[str, Any]:
    return row["inputs"] if isinstance(row, dict) else json.loads(row["detail_json"])["inputs"]


def _value(**inputs: Any) -> float:
    return float(dcf.fcff({**FCFF, **inputs})["value_per_share"])


# --- the engine ------------------------------------------------------------------------------


def test_a_run_with_no_basis_keeps_its_value() -> None:
    assert _value() == pytest.approx(147.5824629835369, rel=1e-12)  # before the input existed
    assert _value(terminal_method="Perpetuity") == pytest.approx(132.19310610968745, rel=1e-12)
    assert (
        dcf.run("fcff", FCFF)["outputs"]
        == dcf.run("fcff", {**FCFF, "margin_basis": "ex_sbc"})["outputs"]
    )


@pytest.mark.parametrize("basis", dcf.BASES)
@pytest.mark.parametrize("method", ["Exit multiple", "Perpetuity"])
def test_a_gaap_margin_is_charged_no_stock_compensation_again(method: str, basis: str) -> None:
    given = {"terminal_method": method, "terminal_basis": basis}
    none = {"near_sbc_pct": 0.0, "terminal_sbc_pct": 0.0}
    gaap = _value(**given, margin_basis="gaap")
    assert gaap == _value(**given, **none) > _value(**given)


def test_one_economic_case_has_one_value_on_either_basis() -> None:
    """The margin less a level stock compensation rate, stated as gaap, is the ex_sbc run."""
    rate: dict[str, Any] = {"near_sbc_pct": 0.05, "terminal_sbc_pct": 0.05}
    before = _value(**rate, near_op_margin=0.25, terminal_op_margin=0.33, margin_basis="ex_sbc")
    after = _value(**rate, near_op_margin=0.20, terminal_op_margin=0.28, margin_basis="gaap")
    assert after == pytest.approx(before, rel=1e-12)


def test_an_unknown_basis_is_refused(store: KernelStore) -> None:
    with pytest.raises(dcf.DcfError, match="unknown margin_basis 'GAAP'"):
        dcf.fcff({**FCFF, "margin_basis": "GAAP"})
    seedable(store, "ACME", 1, 2_400e6)
    with pytest.raises(dcf.DcfError, match="unknown margin_basis"):
        dcf.new(store, "ACME", {"margin_basis": "adjusted"}, on=ON)


# --- the runs --------------------------------------------------------------------------------


def test_a_new_run_states_its_basis_and_a_legacy_run_says_it_does_not(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    inputs, meta = dcf.seed(store, "ACME", on=ON)
    assert inputs["margin_basis"] == "ex_sbc" and "margin_basis" not in meta["source"]["assumed"]
    fresh = dcf.new(store, "ACME", on=ON, preview=True)
    assert _inputs(fresh)["margin_basis"] == "ex_sbc" and "basis_check" not in _source(fresh)
    old = _legacy(store)
    for run in (
        dcf.edit(store, "ACME", {}, on=ON),
        dcf.refresh(store, "ACME", on=ON),
        dcf.rebuild(store, "ACME", on=ON, preview=True),
    ):
        assert "margin_basis" not in _inputs(run)  # stated by the owner, never by a rebuild
        assert _source(run)["basis_check"].startswith("margin basis not stated")
        assert "Check: margin basis not stated" in reader._source_lines(_source(run))  # pyright: ignore[reportPrivateUsage]
    assert dcf.edit(store, "ACME", {}, on=ON)["value"] == old["value"]  # pyright: ignore[reportArgumentType, reportCallIssue]


def test_a_gaap_margin_is_held_to_the_gaap_margin(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)  # GAAP 20%, stock compensation 5%

    def said(margin: str) -> list[str]:
        changes = {"margin_basis": "gaap", "near_op_margin": margin}
        return _source(dcf.new(store, "ACME", changes, on=ON, preview=True))["sbc_check"]

    assert said("0.20") == [] == said("0.18")
    (over,) = said("0.25")
    assert "may not be charged at all" in over and "25.0% [f:" in over


def test_a_gaap_margin_with_no_reported_figures_is_not_a_clean_pass(store: KernelStore) -> None:
    assert dcf.sbc_check(store, "ACME", {**FCFF, "margin_basis": "gaap"}, on=ON) == [
        "near_op_margin 20.0% is not checked as a gaap margin: no reported operating margin is on "
        "file"
    ]


# --- amortization_check ----------------------------------------------------------------------


def _amortized(store: KernelStore, margin: float, **more: Any) -> str | None:
    inputs = {**FCFF, "near_op_margin": margin, "margin_basis": "ex_sbc", **more}
    return dcf.amortization_check(store, "ACME", inputs, on=ON)


def test_a_margin_without_acquired_amortization_is_named(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)  # before stock compensation 25%; D&A 4%
    said = _amortized(store, 0.28)
    assert said and "is not checked" in said and "is on file" in said  # missing, never zero
    assert _amortized(store, 0.26) is None  # near the reported margin: nothing to explain
    _facts(store, {AMORTIZATION: 360}, [("FY", "2025-12-31")])  # 3%
    said = _amortized(store, 0.28)
    assert said and "it counts twice" in said and "3.0% [f:" in said
    assert _amortized(store, 0.25) is None and _amortized(store, 0.40) is None
    assert _amortized(store, 0.28, da_ratio=0.01) is None  # the owner took it out of D&A
    assert _amortized(store, 0.23, margin_basis="gaap")  # held to the 20% margin instead
    assert _amortized(store, 0.28, margin_basis="gaap") is None
    changes = {"near_op_margin": "0.28"}
    source = _source(dcf.new(store, "ACME", changes, on=ON, preview=True))
    assert "counts twice" in source["amortization_check"] and source["sbc_check"] == []


def test_an_acquisition_after_the_fiscal_year_is_seen_in_the_newest_quarters(
    store: KernelStore,
) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    _facts(store, {AMORTIZATION: 60}, [("FY", "2025-12-31")])  # 0.5%: too small to matter
    assert _amortized(store, 0.29) is None
    figures: dict[str, float] = {"fin:revenue": 3_500, "fin:operating_income": 665}  # 19%
    figures |= {"fin:stock_based_compensation": 210, AMORTIZATION: 140}  # 6% and 4%
    _facts(store, figures | {"fin:depreciation_and_amortization": 245}, QUARTERS)
    said = _amortized(store, 0.29)
    assert said and "the year to 2026-09-30 (four quarters)" in said and "4.0% [f:" in said


def test_the_ladder_reads_amortization_of_intangibles_on_its_own_line() -> None:
    (line,) = [x for x in extract.ladders() if f"fin:{x['line_item']}" == AMORTIZATION]
    assert line["rungs"] == [["us-gaap", "AmortizationOfIntangibleAssets"]]


# --- audit -----------------------------------------------------------------------------------


def _fleet(store: KernelStore) -> None:
    """ACME charges stock compensation twice; BETA is clear of GAAP; CORE has no reported
    operating income; DUTY stores a rate of zero; EURO is a bank."""
    _company(store, "ACME", 1)
    _company(store, "BETA", 2)
    _company(store, "CORE", 3, "operating_income")
    _company(store, "DUTY", 4)
    rate: dict[str, Any] = {"near_sbc_pct": 0.05, "terminal_sbc_pct": 0.05}
    _legacy(store, near_op_margin=0.20, **rate)
    _legacy(store, "BETA", near_op_margin=0.25, **rate)
    _legacy(store, "CORE", near_op_margin=0.20, **rate)
    _legacy(store, "DUTY", near_op_margin=0.20, near_sbc_pct=0.0, terminal_sbc_pct=0.0)
    dcf.save(store, "EURO", "bank_excess_return", BANK, on="2026-11-01", source={})


def test_the_audit_names_each_basis_and_writes_nothing(store: KernelStore) -> None:
    _fleet(store)
    before = store.conn.total_changes
    lines = dcf.audit(store, on=ON)
    assert store.conn.total_changes == before
    assert [(x["ticker"], x["basis"]) for x in lines] == [
        ("ACME", "looks_double"),  # what to look at first comes first
        ("DUTY", "gaap"),
        ("CORE", "cannot_judge"),
        ("BETA", "ex_sbc"),
        ("EURO", "not_applicable"),
    ]
    twice, zero, unknown, clear, _ = lines
    assert (twice["input_margin"], twice["reported_gaap_margin"]) == (0.20, 0.20)
    assert (twice["input_sbc_pct"], twice["reported_sbc_pct"]) == (0.05, 0.05)
    assert twice["margin_cite"].startswith("[f:") and twice["sbc_cite"].startswith("[f:")
    rate: dict[str, Any] = {"near_sbc_pct": 0.05, "terminal_sbc_pct": 0.05}
    assert twice["value"] == pytest.approx(_value(**rate))
    assert twice["corrected_value"] == pytest.approx(_value(**rate, margin_basis="gaap"))
    assert twice["change"] == pytest.approx(twice["corrected_value"] / twice["value"] - 1)
    assert "kept at 0.0% but the year reports 5.0%" in zero["why"][0]
    assert unknown["reported_gaap_margin"] is None and unknown["corrected_value"] is None
    assert "no reported operating income is on file" in unknown["why"][0]
    assert clear["corrected_value"] is None and clear["stated"] is None and clear["why"] == []


def _aged(store: KernelStore, ticker: str, change: float) -> None:
    """Make the latest run one that an earlier engine valued: its values move, not its inputs."""
    row = dcf.latest(store, ticker)
    assert row is not None
    detail = json.loads(row["detail_json"])
    for case in dcf.WEIGHTS:
        detail["scenarios"][case]["value_per_share"] *= 1 + change
    store.add_series(
        [
            {k: row[k] for k in row.keys() if k != "id"}  # noqa: SIM118
            | {"value": row["value"] * (1 + change), "observed_on": ON, "supersedes_id": None}
            | {"detail_json": json.dumps(detail)}
        ]
    )
    store.commit()


def test_the_audit_names_a_run_that_an_earlier_engine_valued(store: KernelStore) -> None:
    _fleet(store)
    assert not any("engine_drift" in x for x in dcf.audit(store, on=ON))
    for ticker in ("BETA", "EURO"):  # EURO has no margin to audit, and is still named
        _aged(store, ticker, 0.011)
    lines = dcf.audit(store, on=ON)
    drifted = {x["ticker"]: x["engine_drift"] for x in lines if "engine_drift" in x}
    assert set(drifted) == {"BETA", "EURO"}
    assert {x["ticker"] for x in lines[:4]} == {"ACME", "DUTY", "BETA", "EURO"}
    for found in drifted.values():
        assert set(found["moved"]) == {"bear", "base", "bull"}
        assert found["change"] == pytest.approx(1 / 1.011 - 1)
        assert "kernel dcf refresh values it again" in found["why"]


def test_a_refresh_ends_the_drift(store: KernelStore) -> None:
    _company(store, "ACME", 1)
    _legacy(store, near_op_margin=0.2)
    _aged(store, "ACME", 0.05)
    row = dcf.latest(store, "ACME")
    assert row is not None and dcf.engine_drift(row) is not None
    store.add_series([series_row("price:ACME", 100.0, ON, "price")])
    store.commit()
    new = dcf.refresh(store, "ACME", on=ON)
    assert dcf.engine_drift(new) is None


def test_a_run_that_today_s_engine_cannot_value_is_drift(store: KernelStore) -> None:
    _company(store, "ACME", 1)
    row = dict(_legacy(store))
    detail = json.loads(row["detail_json"])
    del detail["inputs"]["wacc_override" if "wacc_override" in detail["inputs"] else "beta"]
    lost = cast(sqlite3.Row, row | {"detail_json": json.dumps(detail)})
    found = dcf.engine_drift(lost)
    assert found is not None and found["change"] is None
    assert found["why"] == "today's engine cannot value the inputs of this run"


def test_a_stored_rate_of_zero_with_nothing_reported_cannot_be_judged(store: KernelStore) -> None:
    _company(store, "ACME", 1, "stock_based_compensation")
    _legacy(store, near_sbc_pct=0.0)
    (line,) = dcf.audit(store, on=ON)
    assert line["basis"] == "cannot_judge" and line["reported_sbc_pct"] is None


# --- set-basis -------------------------------------------------------------------------------


def test_a_basis_is_shown_before_it_is_saved_and_the_old_run_stays(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    old = _legacy(store, near_sbc_pct=0.05, terminal_sbc_pct=0.05)
    seen = dcf.set_basis(store, "acme", "gaap", "the  margin is GAAP", on=ON)
    assert seen["status"] == "preview" and seen["margin_basis"] == [None, "gaap"]
    assert seen["before"] == old["value"] < seen["after"] and "basis_check" not in seen
    held = dcf.latest(store, "ACME")
    assert held is not None and held["id"] == old["id"]
    done = dcf.set_basis(store, "ACME", "gaap", "the  margin is GAAP", on=ON, save_run=True)
    row = dcf.latest(store, "ACME")
    assert row is not None and done["run"] == f"[s:{row['id']}]" and row["value"] == seen["after"]
    source = _source(row)
    assert (source["kind"], source["from_run"]) == ("basis_correction", f"[s:{old['id']}]")
    assert source["reason"] == "the margin is GAAP" and source["edited"] == ["margin_basis"]
    assert source["inputs_as_of"] == "2026-06-30" and "basis_check" not in source
    kept = {k: v for k, v in _inputs(row).items() if k != "margin_basis"}
    assert kept == _inputs(old) and store.series_by_id([old["id"]])[0]["value"] == old["value"]
    (line,) = dcf.audit(store, on=ON)
    assert (line["basis"], line["stated"]) == ("gaap", "gaap")


def test_stating_the_basis_a_run_is_read_on_moves_no_value(store: KernelStore) -> None:
    old = _legacy(store)
    seen = dcf.set_basis(store, "ACME", "ex_sbc", "checked", on=ON)
    assert seen["after"] == old["value"] and seen["change"] == 0


def test_a_basis_correction_is_refused_without_a_reason_or_a_change(store: KernelStore) -> None:
    with pytest.raises(dcf.DcfError, match="no DCF stored"):
        dcf.set_basis(store, "ACME", "gaap", "why", on=ON)
    _legacy(store)
    for basis, reason, why in (("gaap", " ", "needs a reason"), ("cash", "x", "unknown margin")):
        with pytest.raises(dcf.DcfError, match=why):
            dcf.set_basis(store, "ACME", basis, reason, on=ON, save_run=True)
    dcf.set_basis(store, "ACME", "gaap", "why", on=ON, save_run=True)
    with pytest.raises(dcf.DcfError, match="already stated as gaap"):
        dcf.set_basis(store, "ACME", "gaap", "why", on=ON, save_run=True)
    dcf.save(store, "EURO", "bank_excess_return", BANK, on="2026-11-01", source={})
    with pytest.raises(dcf.DcfError, match="only an fcff run"):
        dcf.set_basis(store, "EURO", "gaap", "why", on=ON)


def test_the_audit_and_set_basis_verbs(
    store: KernelStore, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    old = _legacy(store, near_sbc_pct=0.05, terminal_sbc_pct=0.05)
    end = ["--db", str(tmp_path / "k.db"), "--as-of", ON]
    assert cli.main(["dcf", "audit", *end]) == 0
    (line,) = json.loads(capsys.readouterr().out)
    assert line["basis"] == "looks_double" and line["run"] == f"[s:{old['id']}]"
    args = ["dcf", "set-basis", *end, "--ticker", "ACME", "--reason", "GAAP margin"]
    assert cli.main(args) == 2 and "--basis" in capsys.readouterr().err
    args += ["--basis", "gaap"]
    assert cli.main(args) == 0 and json.loads(capsys.readouterr().out)["status"] == "preview"
    held = dcf.latest(store, "ACME")
    assert held is not None and held["id"] == old["id"]
    assert cli.main([*args, "--save"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "saved"
    held = dcf.latest(store, "ACME")
    assert held is not None and held["id"] != old["id"]
    assert cli.main([*args, "--save"]) == 1 and "already stated" in capsys.readouterr().err


# --- the assumption pass and the sheet -------------------------------------------------------


def test_the_assumption_pass_reads_a_gaap_run_before_stock_compensation(
    store: KernelStore,
) -> None:
    rate: dict[str, Any] = {"near_sbc_pct": 0.05, "terminal_sbc_pct": 0.04}
    plain = dcf_assume.context(store, "ACME", {**FCFF, **rate}, on=ON)
    gaap = {**FCFF, **rate, "margin_basis": "gaap", "near_op_margin": 0.15}
    gaap["terminal_op_margin"] = 0.24
    shown = [
        json.loads(text.rpartition("\n")[2])
        for text in (plain, dcf_assume.context(store, "ACME", gaap, on=ON))
    ]
    assert shown[1] == pytest.approx(shown[0]) and "margin_basis" not in shown[1]


def test_a_proposed_margin_is_put_on_the_basis_of_a_gaap_run(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)  # GAAP 20%, stock compensation 5%
    rate: dict[str, Any] = {"near_sbc_pct": 0.05, "terminal_sbc_pct": 0.04, "margin_basis": "gaap"}
    records = [assumption_record(f, "") | {"anchor": "The release."} for f in DRIVERS]
    answer = assumption_answer("", near_term_op_margin=0.26, assumption_records=records)

    def propose() -> dict[str, Any]:
        def fake(prompt: str) -> llm.Completion:
            return llm.Completion(text=json.dumps(answer), model="test")

        return dcf_assume.propose(store, "ACME", on=ON, complete=fake)

    _legacy(store, **rate)
    got = propose()
    assert got["changes"]["near_op_margin"] == "0.21"
    assert got["changes"]["terminal_op_margin"] == "0.24"
    assert not [x for x in got["record_issues"] if "sbc" in x or "basis" in x]
    rate["near_sbc_pct"] = 0.0
    _legacy(store, **rate)  # no safe conversion: it cannot be saved
    got = propose()
    assert [x for x in got["record_issues"] if "is not the reported stock compensation" in x]
    with pytest.raises(dcf.DcfError, match="cannot be saved"):
        dcf_assume.save(store, "ACME", got, on=ON)


def test_the_words_of_a_gaap_run_name_the_basis_it_stores(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)  # GAAP 20%, stock compensation 5%
    rate: dict[str, Any] = {"near_sbc_pct": 0.05, "terminal_sbc_pct": 0.04}
    records = [assumption_record(f, "") | {"anchor": "The release."} for f in DRIVERS]
    answer = assumption_answer("", near_term_op_margin=0.26, assumption_records=records)
    answer["narrative"] = "The GAAP margin widens as sales grow faster than staff."
    asked: list[str] = []

    def propose() -> dict[str, Any]:
        def fake(prompt: str) -> llm.Completion:
            asked.append(prompt)
            return llm.Completion(text=json.dumps(answer), model="test")

        return dcf_assume.propose(store, "ACME", on=ON, complete=fake)

    _legacy(store, **rate, margin_basis="ex_sbc")
    assert all("basis_note" not in rec for rec in propose()["why"].values())
    assert "This run stores its margins as GAAP" not in asked[0]
    _legacy(store, **rate, margin_basis="gaap")
    got = propose()
    assert "call the model's margins GAAP, after stock compensation" in asked[1]
    note = (
        "The run stores a GAAP margin of 21.0%, after stock compensation. "
        "Before it, the margin is 26.0%."
    )
    assert got["why"]["near_op_margin"]["basis_note"] == note
    assert note in reader.assume_page(store, "ACME", got)
    run = json.loads(dcf_assume.save(store, "ACME", got, on=ON)["detail_json"])
    assert run["inputs"]["near_op_margin"] == 0.21
    assert run["source"]["assumption_pass"]["why"]["near_op_margin"]["basis_note"] == note


def test_new_segment_growth_drops_the_notes_on_the_path_it_replaced(store: KernelStore) -> None:
    notes = {
        "seg:Core:near": "Core grows 45%.",
        "seg:Core:terminal": "Core fades to 5%.",
        "seg:Core:base": "Core revenue, FY2025.",
        "seg:New:terminal": "New fades to 6%.",
        "growth_fade_curvature": "Front-loads the fade from 45% to 5%.",
        "beta": "Cyclical.",
    }
    source = {"kind": "owner_edit", "reasons": notes}
    dcf.save(store, "ACME", "fcff", FCFF, on="2026-11-01", source=source)

    def kept(changes: dict[str, str], note: dict[str, Any] | None = None) -> set[str]:
        return set(_source(dcf.edit(store, "ACME", changes, on=ON, note=note))["reasons"])

    fresh: dict[str, Any] = {"assumption_pass": {}}
    assert kept({"tax_rate": "0.2"}, fresh) == set(notes)
    assert kept({"seg:Core:term": "0.03"}, fresh) == {"seg:Core:base", "seg:New:terminal", "beta"}
