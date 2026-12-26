"""The shared DCF assumptions: versions, the seed, re-pricing every model and the reader
page. Synthetic tickers and values only."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import __main__ as cli
from kernel import dcf, reader
from kernel.store import KernelStore
from kernel.tests.dcf_synthetic import FCFF, HOLDCO, ONON, PLATFORM
from kernel.tests.test_k7 import seedable, series_row

SET = {"risk_free_rate": 0.04, "equity_risk_premium": 0.05, "tax_rate": 0.25}


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    kernel.commit()
    yield kernel
    kernel.close()


def test_each_change_is_a_new_version_and_bad_rates_are_refused(store: KernelStore) -> None:
    with pytest.raises(dcf.DcfError, match="every value"):
        dcf.set_shared(store, {"tax_rate": 0.2}, on="2026-06-15")
    with pytest.raises(dcf.DcfError, match="decimal"):
        dcf.set_shared(store, {**SET, "risk_free_rate": 4.3}, on="2026-06-15")
    with pytest.raises(dcf.DcfError, match="unknown"):
        dcf.set_shared(store, {**SET, "beta": 1.0}, on="2026-06-15")
    first = dcf.set_shared(store, SET, on="2026-06-15")
    assert dcf.set_shared(store, SET, on="2026-11-30") == first  # nothing moved: no version
    second = dcf.set_shared(store, {"tax_rate": 0.2}, on="2026-11-30", note="new law")
    store.commit()
    history = dcf.shared_history(store)
    assert [h["version"] for h in history] == [1, 2]
    assert history[0]["values"] == SET  # the first version is kept as it was
    assert second["values"] == {**SET, "tax_rate": 0.2} and dcf.shared(store) == history[-1]


def test_a_new_run_seeds_from_the_shared_set_and_keeps_the_reported_tax(
    store: KernelStore,
) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    plain = dcf.new(store, "ACME", on="2026-11-20", preview=True)
    assert isinstance(plain, dict) and "shared" not in plain["source"]
    dcf.set_shared(store, SET, on="2026-06-15")
    store.commit()
    saved = dcf.new(store, "ACME", {"beta": "1.2"}, on="2026-11-20")
    assert not isinstance(saved, dict)
    detail = json.loads(saved["detail_json"])
    inputs, source = detail["inputs"], detail["source"]
    assert {k: inputs[k] for k in SET} == SET
    assert source["shared"] == {"version": 1}
    assert source["reported_tax_rate"]["value"] == pytest.approx(0.2)  # 420 / 2,100
    assert "tax_rate" not in source["from_facts"] and "tax_rate" not in source["assumed"]
    edited = dcf.edit(store, "ACME", {"tax_rate": "0.3"}, on="2026-11-21")
    assert not isinstance(edited, dict)
    assert json.loads(edited["detail_json"])["source"]["shared"] == {
        "version": 1,
        "overridden": ["tax_rate"],
    }


def test_reprice_all_previews_then_saves_each_moved_model_with_its_version(
    store: KernelStore,
) -> None:
    for ticker, engine, inputs in (
        ("ACME", "fcff", FCFF),
        ("ONX", "onon_economic_fcff", ONON),
    ):
        dcf.save(store, ticker, engine, inputs, on="2026-11-01", source={"kind": "test"})
    store.commit()
    with pytest.raises(dcf.DcfError, match="no shared"):
        dcf.reprice_all(store, on="2026-11-30")
    dcf.set_shared(store, {**SET, "risk_free_rate": FCFF["risk_free_rate"] + 0.01}, on="2026-11-30")
    lines = {line["ticker"]: line for line in dcf.reprice_all(store, on="2026-11-30")}
    assert lines["ONX"]["status"] == "not_shared"
    acme = lines["ACME"]
    assert acme["status"] == "preview" and "risk_free_rate" in acme["moved"]
    assert acme["after"] < acme["before"]  # a higher discount rate, a lower value
    unsaved = dcf.latest(store, "ACME")
    assert unsaved is not None and unsaved["observed_on"] == "2026-11-01"
    saved = {
        line["ticker"]: line for line in dcf.reprice_all(store, on="2026-11-30", save_runs=True)
    }
    store.commit()
    row = dcf.latest(store, "ACME")
    assert row is not None and saved["ACME"]["run"] == f"[s:{row['id']}]"
    source = json.loads(row["detail_json"])["source"]
    assert (source["kind"], source["shared"], source["inputs_as_of"]) == (
        "shared_reprice",
        {"version": 1},
        "2026-11-01",
    )
    again = {line["ticker"]: line for line in dcf.reprice_all(store, on="2026-11-30")}
    assert again["ACME"]["status"] == "current"
    assert not any("engine_drift" in line for line in again.values())


def test_reprice_all_names_a_run_whose_value_today_s_engine_no_longer_gives(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also where no shared input moves: such a line said only "current" before."""
    dcf.save(store, "ACME", "fcff", FCFF, on="2026-11-01", source={"kind": "test"})
    dcf.save(store, "ONX", "onon_economic_fcff", ONON, on="2026-11-01", source={"kind": "test"})
    dcf.set_shared(store, {k: FCFF[k] for k in SET}, on="2026-11-30")
    store.commit()
    real = dcf.case_values

    def later(engine: str, i: Any) -> dict[str, float | None]:
        return {k: v if v is None else v * 0.99 for k, v in real(engine, i).items()}

    monkeypatch.setattr(dcf, "case_values", later)
    lines = {x["ticker"]: x for x in dcf.reprice_all(store, on="2026-11-30")}
    assert (lines["ACME"]["status"], lines["ONX"]["status"]) == ("current", "not_shared")
    for line in lines.values():
        assert line["engine_drift"]["change"] == pytest.approx(-0.01)
    page = reader.shared_page(store, list(lines.values()))
    assert "Older engine: " in page and " stored, " in page and " today" in page


def _treasury(store: KernelStore, percent: float, day: str) -> None:
    row = series_row("macro:us_10y", percent, day, "price")
    store.add_series([{**row, "ticker": "MACRO", "unit": "pct"}])
    store.commit()


@pytest.mark.parametrize(
    ("percent", "said"),
    [(4.84, "54 bps below"), (4.00, "30 bps above"), (4.55, None), (4.05, None), (4.56, "26 bps")],
)
def test_a_drifted_risk_free_rate_is_named_and_never_moved(
    store: KernelStore, percent: float, said: str | None
) -> None:
    dcf.set_shared(store, {**SET, "risk_free_rate": 0.04}, on="2026-05-01")
    dcf.set_shared(store, {"risk_free_rate": 0.043}, on="2026-06-15")
    _treasury(store, percent, "2026-12-15")
    first, current = dcf.shared_history(store)
    assert "rate_check" not in first and current == dcf.shared(store)
    assert current["values"]["risk_free_rate"] == 0.043
    if said is None:
        assert "rate_check" not in current
        return
    warned = current["rate_check"]
    assert said in warned and f"{percent:.2f}% (2026-12-15)" in warned
    assert "4.30% (set 2026-06-15)" in warned
    assert "rate_check" not in (dcf.shared(store, "2026-12-14") or {})  # not yet observed


def test_every_run_on_the_shared_rate_keeps_the_drift_warning(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    dcf.set_shared(store, {**SET, "risk_free_rate": 0.043}, on="2026-06-15")
    _treasury(store, 4.84, "2026-11-18")
    row = dcf.new(store, "ACME", on="2026-11-20")
    assert not isinstance(row, dict)
    assert "54 bps below" in dcf.as_dict(row)["source"]["rate_check"]  # as saved with the run
    refreshed = dcf.refresh(store, "ACME", on="2026-11-21")
    assert "54 bps below" in dcf.as_dict(refreshed)["source"]["rate_check"]
    seen = dcf.rebuild(store, "ACME", on="2026-11-22", preview=True)
    assert isinstance(seen, dict) and seen["inputs"]["risk_free_rate"] == 0.043
    (note,) = seen["source"]["not_refreshed"]
    assert "54 bps below" in note
    assert "54 bps below the US 10-year yield 4.84%" in reader.rebuild_page("ACME", seen)
    for engine, inputs, warned in (
        ("platform_fcfe", PLATFORM | {"risk_free_rate": 0.043}, True),
        ("holdco_sotp", HOLDCO, False),
    ):
        dcf.save(store, "ACME", engine, inputs, on="2026-11-23", source={})
        seen = dcf.rebuild(store, "ACME", on="2026-11-24", preview=True)
        assert isinstance(seen, dict)
        assert ("54 bps below" in " ".join(seen["source"]["not_refreshed"])) == warned


def test_a_run_on_its_own_risk_free_rate_has_no_shared_rate_warning(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    dcf.set_shared(store, {**SET, "risk_free_rate": 0.043}, on="2026-06-15")
    _treasury(store, 4.84, "2026-11-18")
    dcf.new(store, "ACME", on="2026-11-20")
    own = {"risk_free_rate": "0.0484"}
    row = dcf.edit(store, "ACME", own, on="2026-11-21")
    assert not isinstance(row, dict) and "rate_check" not in dcf.as_dict(row)["source"]
    seen = dcf.rebuild(store, "ACME", on="2026-11-22", preview=True)
    assert isinstance(seen, dict) and seen["source"]["not_refreshed"] == []
    dcf.save(store, "ACME", "platform_fcfe", PLATFORM | {"risk_free_rate": 0.043},
             on="2026-11-23", source={})  # fmt: skip
    seen = dcf.rebuild(store, "ACME", own, on="2026-11-24", preview=True)  # set in the rebuild
    assert isinstance(seen, dict)
    assert "10-year" not in " ".join(seen["source"]["not_refreshed"])


def test_a_saved_reprice_keeps_the_checks_of_its_new_inputs(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)  # GAAP 20%, stock compensation 5%
    dcf.set_shared(store, SET, on="2026-06-15")
    _treasury(store, 4.84, "2026-11-18")
    dcf.new(store, "ACME", {"near_op_margin": "0.12"}, on="2026-11-20")
    for rate, drifted in ((0.043, True), (0.0484, False)):
        dcf.set_shared(store, {"risk_free_rate": rate}, on="2026-11-21")
        (line,) = dcf.reprice_all(store, on="2026-11-21", save_runs=True)
        row = dcf.latest(store, "ACME")
        assert row is not None and line["run"] == f"[s:{row['id']}]"
        source = dcf.as_dict(row)["source"]
        assert "charged twice" in source["sbc_check"][0]
        assert ("rate_check" in source) == drifted


def test_the_reader_page_sets_a_version_and_previews_a_reprice(store: KernelStore) -> None:
    assert "No shared set is stored yet." in reader.shared_page(store)
    with pytest.raises(ValueError, match="percent"):
        reader.shared_post(store, {"action": "set", "risk_free_rate": "x"})
    form = {"action": "set", "risk_free_rate": "4.3", "equity_risk_premium": "4.5"}
    assert reader.shared_post(store, {**form, "tax_rate": "24"}) is None
    current = dcf.shared(store)
    assert current is not None and current["values"]["risk_free_rate"] == pytest.approx(0.043)
    dcf.save(store, "ACME", "fcff", FCFF, on="2026-11-01", source={"kind": "test"})
    store.commit()
    lines = reader.shared_post(store, {"action": "preview"})
    assert lines is not None and lines[0]["status"] == "preview"
    page = reader.shared_page(store, lines)
    assert "Save 1 new runs" in page and "4.30%" in page and "Version 1" in page
    assert "/dcf/assumptions" in reader.dcf_panel(store, "ACME")


def test_the_cli_shows_and_sets_the_shared_set(
    store: KernelStore, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = Path(str(store.path))
    sets = ["--set", "risk_free_rate=0.04", "--set", "equity_risk_premium=0.05"]
    assert cli.main(["dcf", "shared", "--db", str(db), *sets, "--set", "tax_rate=0.25"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["values"] == SET
    assert cli.main(["dcf", "reprice-all", "--db", str(db)]) == 0
    assert json.loads(capsys.readouterr().out) == []
