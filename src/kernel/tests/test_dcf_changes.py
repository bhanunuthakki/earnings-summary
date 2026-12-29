"""Owner edits kept through later runs and explained by the change bridge. Synthetic data only."""

from __future__ import annotations

import json
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from kernel import dcf, dcf_assume, dcf_changes, reader
from kernel.store import KernelStore
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests import dcf_synthetic as synthetic
from kernel.tests.test_dcf_drivers import SETS

ENGINE, DAY, LATER = "driver:acv", kit.ON, "2026-11-23"
DOLLARS = {k: v for k, v in synthetic.ACV.items() if k not in ("adr_ratio", "fx_to_usd")}
ANCHOR = "base:expansion:y5"


def _detail(row: Any) -> dict[str, Any]:
    return json.loads(row["detail_json"])


def test_an_owner_number_holds_until_it_is_released(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "NOW")
    kit.evidence(store, "NOW")
    kit.saved(store, "NOW", ENGINE, DOLLARS)
    dcf.edit(store, "NOW", {"cash_m": "123"}, on=LATER, reason="Cash held for a purchase")
    store.commit()
    built = dcf.rebuild(store, "NOW", on=LATER)
    assert not isinstance(built, dict)
    store.commit()
    detail = _detail(built)
    assert detail["inputs"]["cash_m"] == 123.0
    (held,) = detail["source"]["overrides"]
    assert (held["key"], held["from"], held["reason"]) == (
        "cash_m",
        DOLLARS["cash_m"],
        "Cash held for a purchase",
    )
    page = reader.dcf_panel(store, "NOW")
    for words in ("Numbers the owner set", "Cash held for a purchase", "Tests of the end value"):
        assert words in page
    dcf.edit(store, "NOW", {}, on=LATER, release=["cash_m"])
    store.commit()
    free = dcf.latest(store, "NOW")
    assert free is not None and "overrides" not in _detail(free)["source"]
    with pytest.raises(dcf.DcfError, match="not a number the owner set"):
        dcf.edit(store, "NOW", {}, on=LATER, release=["cash_m"])


def _shared_rate(store: KernelStore) -> Any:
    rates = {"risk_free_rate": 0.05, "equity_risk_premium": 0.05, "tax_rate": 0.2}
    dcf.set_shared(store, rates, on=LATER)
    dcf.reprice_all(store, on=LATER, save_runs=True)
    return dcf.latest(store, "NOW")


def _assumed(store: KernelStore) -> Any:
    """A proposal that moves an owner number and another one: only the other one is stored."""
    base = dcf.latest(store, "NOW")
    assert base is not None
    moves = {"cash_m": "9", "bear:expansion:y5": "0.1"}
    return dcf_assume.save(
        store, "NOW", {"from_run": f"[s:{base['id']}]", "changes": moves}, on=LATER
    )


def _taxed(store: KernelStore) -> Any:
    return dcf.edit(store, "NOW", {"tax_rate": "0.2"}, on=LATER, reason="Test")


LATER_RUNS: dict[str, Callable[[KernelStore], Any]] = {
    "refresh": partial(dcf.refresh, ticker="NOW", on=LATER),
    "rebuild": partial(dcf.rebuild, ticker="NOW", on=LATER),
    "edit": _taxed,
    "reprice_all": _shared_rate,
    "assume": _assumed,
}


@pytest.mark.parametrize("name", LATER_RUNS)
def test_every_later_run_keeps_the_owner_number_and_its_record(tmp_path: Path, name: str) -> None:
    store = kit.store_for(tmp_path, "NOW")
    kit.evidence(store, "NOW")
    kit.saved(store, "NOW", ENGINE, DOLLARS)
    first = dcf.edit(store, "NOW", {"cash_m": "123"}, on=DAY, reason="Cash held")
    store.commit()
    assert not isinstance(first, dict)
    (record,) = _detail(first)["source"]["overrides"]
    then = LATER_RUNS[name](store)
    store.commit()
    assert then["id"] != first["id"] and _detail(then)["inputs"]["cash_m"] == 123.0
    assert record in _detail(then)["source"]["overrides"]


MODELS: dict[str, tuple[str, dict[str, Any], dict[str, Any]]] = {
    "driver": (
        ENGINE,
        DOLLARS,
        {"price": 41.0, "cash_m": 700.0, ANCHOR: 0.2, "base:sbc:y5": 0.1, "ronic": 0.3},
    ),
    "fcff": (
        "fcff",
        synthetic.FCFF,
        {"beta": 1.3, "cash_m": 10.0, "tax_rate": 0.3, "exit_multiple": 9.0},
    ),
    "bank": ("bank_excess_return", synthetic.BANK, {"g_term": 0.02}),
}


@pytest.mark.parametrize("name", MODELS)
def test_the_steps_add_up_in_their_order(tmp_path: Path, name: str) -> None:
    engine, inputs, moved = MODELS[name]
    store = kit.store_for(tmp_path, "ACME")
    first = kit.saved(store, "ACME", engine, inputs)
    then = kit.saved(store, "ACME", engine, {**inputs, **moved}, on=LATER)
    held = dcf_changes.bridge(first, then)
    assert held is not None
    order = [label for label, _ in dcf_changes.STEPS]
    places = [order.index(x["label"]) for x in held["steps"]]
    assert places == sorted(set(places)) and len(places) >= min(len(moved), 4)
    total = sum(x["effect"] for x in held["steps"])
    assert held["before"] + total == pytest.approx(held["after"], abs=1e-9)
    assert (held["before"], held["after"]) == (first["value"], then["value"])


def test_another_engine_is_one_step(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "ACME")
    first = kit.saved(store, "ACME", "fcff", synthetic.FCFF)
    then = kit.saved(store, "ACME", "bank_excess_return", synthetic.BANK, on=LATER)
    held = dcf_changes.bridge(first, then)
    assert held is not None
    (step,) = held["steps"]
    assert step["label"] == dcf_changes.ENGINE_STEP
    assert step["effect"] == pytest.approx(then["value"] - first["value"])


def test_bridge_pre_allowance_to_allowance_run_groups_allowance_cleanly(tmp_path: Path) -> None:
    """Regression test (P1-3): bridging a pre-allowance take_rate run (like #482310) to one that
    adds open:credit_allowance_m + credit_allowance_pct (like #482314) must keep both allowance
    keys together in 'Investment, tax and working capital' without raising or falling into
    'Model or calculation rule'."""
    engine = "driver:take_rate"
    assert dcf_changes.step_of(engine, "open:credit_allowance_m") == 5
    assert dcf_changes.step_of(engine, "credit_allowance_pct") == 5
    assert dcf_changes.step_of(engine, "credit_allowance_pct:1") == 5
    assert dcf_changes.step_of(engine, "ytd:credit_provision_addback_m") == 0

    store = kit.store_for(tmp_path, "MELI")
    try:
        pre = SETS["MELI"] | {"credit_funded_share": 0.55}
        post = pre | {
            "price": pre["price"] + 50.0,
            "open:credit_allowance_m": pre["open:credit_book_m"] * 0.25,
            "credit_allowance_pct": 0.25,
            "ytd:quarters": 3,
            "ytd:operating_cash_flow_m": 3_600.0,
            "ytd:capex_m": 1_300.0,
            "ytd:sbc_m": 270.0,
            "ytd:credit_cash_m": -810.0,
            "ytd:credit_provision_addback_m": 0.0,
        }
        first = kit.saved(store, "MELI", engine, pre, on=DAY)
        then = kit.saved(store, "MELI", engine, post, on=LATER)
        held = dcf_changes.bridge(first, then)
        assert held is not None
        labels = [s["label"] for s in held["steps"]]
        assert dcf_changes.ENGINE_STEP not in labels
        assert "Several groups of inputs together" not in labels
        assert "Investment, tax and working capital" in labels
        inv_step = next(
            s for s in held["steps"] if s["label"] == "Investment, tax and working capital"
        )
        assert set(inv_step["inputs"]) == {"open:credit_allowance_m", "credit_allowance_pct"}
        assert "Credit loss allowance" in inv_step["why"]
        assert inv_step["effect"] > 0
        total = sum(s["effect"] for s in held["steps"])
        assert held["before"] + total == pytest.approx(held["after"], abs=1e-9)

        # A subsequent allowance-rate-only edit must stay in Investment/tax/WC, not engine rules.
        later_inputs = post | {"credit_allowance_pct": 0.28}
        later_row = kit.saved(store, "MELI", engine, later_inputs, on="2026-11-24")
        rate_bridge = dcf_changes.bridge(then, later_row)
        (only_step,) = rate_bridge["steps"]
        assert only_step["label"] == "Investment, tax and working capital"
        assert only_step["inputs"] == ["credit_allowance_pct"]
        assert "Credit loss allowance, share of gross loans: 25.00% to 28.00%" in only_step["why"]
        assert rate_bridge["before"] + only_step["effect"] == pytest.approx(
            rate_bridge["after"], abs=1e-9
        )
    finally:
        store.close()
