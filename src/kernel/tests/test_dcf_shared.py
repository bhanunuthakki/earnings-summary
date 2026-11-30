"""The shared DCF assumptions: versions, the seed, re-pricing every model, the carry and the
reader page. Synthetic tickers and values only."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from kernel import __main__ as cli
from kernel import dcf, legacy, reader
from kernel.store import KernelStore
from kernel.tests import legacy_schema
from kernel.tests.dcf_synthetic import FCFF, ONON
from kernel.tests.test_k7 import seedable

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


def test_the_legacy_set_is_carried_once(store: KernelStore, tmp_path: Path) -> None:
    legacy_db = tmp_path / "legacy.db"
    conn = legacy_schema.create(legacy_db)
    conn.execute("CREATE TABLE global_dcf_assumptions (field TEXT, value REAL, updated_at TEXT)")
    conn.executemany(
        "INSERT INTO global_dcf_assumptions (field, value, updated_at) VALUES (?, ?, ?)",
        [(k, v, "2026-06-15T06:27:28") for k, v in SET.items()],
    )
    conn.commit()
    conn.close()
    assert legacy.copy_dcf_shared(store, legacy_db) == {
        "copied": 1,
        "version": 1,
        "set_on": "2026-06-15",
    }
    assert legacy.copy_dcf_shared(store, legacy_db)["copied"] == 0
    current = dcf.shared(store)
    assert current is not None and current["values"] == SET and current["source"] == "legacy"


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
