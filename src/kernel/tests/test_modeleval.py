"""An offline evaluation asks the question production asks. Every answer is synthetic: no test
calls a model."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest

from kernel import dcf_assume, llm, modeleval
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests.dcf_synthetic import ACV, FCFF


@pytest.mark.parametrize(
    ("ticker", "engine", "inputs"),
    [
        ("ACME", "fcff", FCFF | {"margin_basis": "gaap", "exit_multiple_y5": 18.0}),
        ("ACME", "fcff", FCFF | {"strategic_investments_m": 120.0}),
        ("NOW", "driver:acv", ACV | {"strategic_investments_m": 120.0}),
    ],
)
def test_a_captured_dcf_case_holds_the_prompt_the_assumption_pass_sends(
    tmp_path: Path, ticker: str, engine: str, inputs: dict[str, Any]
) -> None:
    store = kit.store_for(tmp_path, ticker)
    kit.evidence(store, ticker)
    store.add_to_list("evaluation", ticker, added_at="2026-11-01T00:00:00+00:00")
    kit.saved(store, ticker, engine, inputs)
    made = modeleval.capture(store, tmp_path / "cases", ["dcf"])
    (case,) = modeleval.load(tmp_path / "cases")
    assert made == [case["id"]]

    sent: list[str] = []

    def fake(prompt: str) -> llm.Completion:
        sent.append(prompt)
        return llm.Completion(text=json.dumps({}), model="test")

    dcf_assume.propose(store, ticker, on=dt.date.today().isoformat(), complete=fake)
    assert case["prompt"] == sent[0]
    if engine == "fcff":
        gaap = inputs.get("margin_basis") == "gaap"
        assert ("This run stores its margins as GAAP" in case["prompt"]) is gaap
        assert '"exit_multiple_y5": 18.0' in case["prompt"].partition("</evidence>")[2]
    store.close()
