"""The assumption pass on both model types: the live writer skill, the margin basis each task
states, the levers of a spec, the bounds, the record rules and the owner's own numbers. Every
answer is synthetic: no test calls a model."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from kernel import dcf, dcf_archetypes, dcf_assume, dcf_drivers, llm, loop, reader
from kernel.store import KernelStore
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests.dcf_synthetic import ACV, ACV_CORE, FCFF
from kernel.tests.test_dcf_edges import assumption_answer, revenue_cite

ENGINE = "driver:acv"
_Y5 = {"bear:exit_multiple_y5": 10.0, "base:exit_multiple_y5": 14.0, "bull:exit_multiple_y5": 18.0}
DOLLARS = {k: v for k, v in ACV.items() if k not in ("adr_ratio", "fx_to_usd")} | _Y5
MODELS = {"NOW": DOLLARS, "VEEV": ACV_CORE | _Y5}


def _store(path: Path, ticker: str, source: dict[str, Any] | None = None) -> KernelStore:
    store = kit.store_for(path, ticker)
    kit.evidence(store, ticker)
    kit.saved(store, ticker, ENGINE, MODELS[ticker], source=source)
    return store


def _cite(store: KernelStore, ticker: str) -> str:
    found = dcf_assume.facts.get(store, ticker, ["fin:revenue"]).facts
    return max((f for f in found if f.period_type == "FY"), key=lambda f: f.period_end).cite


def _answer(ticker: str, cite: str, **levers: Any) -> dict[str, Any]:
    """An answer that gives the model's own values back, except ``levers`` (``bear__expansion``)."""
    spec, inputs = dcf_drivers.load_spec(ticker), MODELS[ticker]
    assert spec is not None
    own: dict[str, dict[str, Any]] = {}
    for v in spec.levers:
        yearly = v.key not in ("exit_multiple", "exit_multiple_y5")
        own[v.key] = {
            case: [inputs[f"{case}:{v.key}:y{y}"] for y in dcf_archetypes.ANCHORS]
            if yearly
            else inputs.get(f"{case}:{v.key}")
            for case in dcf_drivers.CASES
        }
    for name, value in levers.items():
        case, _, key = name.partition("__")
        own[key][case] = value
    return {
        "levers": own,
        "narrative": f"Revenue was $950 million {cite}. Expansion carries the growth.",
        "reasoning": "Expansion is the largest judgment. Growth carries the case, not margin.",
        "consensus_comparison": "The proposal is above consensus because fewer customers leave.",
        "owner_conflicts": [],
        "assumption_records": [
            {
                "field": v.key,
                "anchor_class": "judgment",
                "anchor": "The company does not disclose it.",
                "counter_argument": "Buyers could cut seats, so the value is too high.",
                "confidence": "low",
                "observable": "The renewal rate in the quarterly release.",
            }
            for v in spec.levers
        ],
    }


def _propose(store: KernelStore, ticker: str, answer: dict[str, Any]) -> tuple[dict[str, Any], str]:
    seen: list[str] = []

    def fake(prompt: str) -> llm.Completion:
        seen.append(prompt)
        return llm.Completion(text=json.dumps(answer), model="test")

    got = dcf_assume.propose(store, ticker, on=kit.ON, complete=fake)
    return got, seen[0]


@pytest.mark.parametrize("ticker", MODELS)
def test_a_driver_model_gets_a_proposal_for_each_lever_of_its_spec(
    tmp_path: Path, ticker: str
) -> None:
    store = _store(tmp_path, ticker)
    moved = [0.21, 0.19, 0.15, 0.11]
    answer = _answer(ticker, _cite(store, ticker), base__expansion=moved, bull__exit_multiple=16)
    got, asked = _propose(store, ticker, answer)
    assert got["changes"] == {
        "base:expansion:y1": "0.21",
        "base:expansion:y2": "0.19",
        "base:expansion:y5": "0.15",
        "base:expansion:y10": "0.11",
        "bull:exit_multiple": "16.0",
    }
    assert (got["record_issues"], got["refused"], got["conflicts"]) == ([], {}, {})
    assert got["preview"]["base"] > 0 and got["why"]["expansion"]["confidence"] == "low"
    # the spec's levers and no other are asked for, with the evidence a driver model reads
    spec = dcf_drivers.load_spec(ticker)
    assert spec is not None and all(f"lever {v.key}: {v.label}" in asked for v in spec.levers)
    assert ("overlay_uplift" in asked) == (spec.overlay is not None)
    for told in ("company guidance for the year", "peer forward P/E, CRM", "own forward P/E"):
        assert told in asked
    row = dcf_assume.save(store, ticker, got, on=kit.ON)
    detail = json.loads(row["detail_json"])
    assert detail["inputs"]["base:expansion:y1"] == 0.21
    assert set(detail["source"]["assumption_pass"]["why"]) == {v.key for v in spec.levers}
    assert not detail["source"].get("overrides")  # a model proposal is not the owner's number


def test_the_method_is_the_live_skill_and_each_task_states_its_margin_basis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path, "NOW")
    driver = _propose(store, "NOW", _answer("NOW", _cite(store, "NOW")))[1]
    fcff = dcf_assume.prompt("ACME", "evidence", ["Core"])
    skill = loop.skill("dcf")
    assert skill in driver and skill in fcff
    assert "Margin basis of this task: gaap." in driver and "Never add it back" in driver
    assert "never from GAAP operating income" not in driver
    assert "Margin basis of this task: ex_sbc." in fcff and "charge it twice" in fcff
    monkeypatch.setattr(loop, "skill", lambda name="readout": f"METHOD {name}")
    assert "METHOD dcf" in dcf_assume.prompt("ACME", "evidence", ["Core"])


def test_the_skill_repeats_no_limit_that_code_owns() -> None:
    body = loop.skill("dcf").partition("# Kernel DCF writer")[2]
    figures = [w for w in body.split() if any(c.isdigit() for c in w)]
    assert all(w[0].isdigit() and w.endswith(".") and len(w) == 2 for w in figures)  # list numbers


@pytest.mark.parametrize("basis", [None, "ex_sbc"])
def test_an_fcff_run_keeps_its_answer_shape_and_basis(tmp_path: Path, basis: str | None) -> None:
    store = kit.store_for(tmp_path, "ACME")
    kit.evidence(store, "ACME")
    kit.saved(store, "ACME", "fcff", FCFF | ({"margin_basis": basis} if basis else {}))
    got, asked = _propose(store, "ACME", assumption_answer(revenue_cite(store)))
    assert "Margin basis of this task: ex_sbc." in asked and '"levers"' not in asked
    assert got["changes"]["near_op_margin"] == "0.22" and got["record_issues"] == []
    assert got["changes"]["seg:Core:near"] == "0.1" and got["conflicts"] == {}


def test_a_value_out_of_bounds_is_refused_and_never_clipped(tmp_path: Path) -> None:
    store = _store(tmp_path, "NOW")
    answer = _answer(
        "NOW",
        _cite(store, "NOW"),
        base__sbc=[0.12, 1.4, 0.1, 0.09],
        bear__exit_multiple=500,
        bull__capex=[0.05, 0.05],  # two years of four: which ones is not known
        base__expansion=[0.21, "high", True, 0.1],
    )
    answer["levers"]["pricing"] = {"base": 0.1}
    got, _ = _propose(store, "NOW", answer)
    assert got["refused"] == {
        "base:sbc:y2": 1.4,
        "bear:exit_multiple": 500,
        "bull:capex": [0.05, 0.05],
        "base:expansion:y2": "high",
        "base:expansion:y5": True,
        "pricing": {"base": 0.1},
    }
    assert got["changes"] == {"base:sbc:y10": "0.09", "base:expansion:y1": "0.21"}


def test_missing_evidence_keeps_the_current_value(tmp_path: Path) -> None:
    store = _store(tmp_path, "NOW")
    answer = _answer(
        "NOW", _cite(store, "NOW"), bear__contraction=None, base__expansion=[0.21, None, 0.14, 0.1]
    )
    got, _ = _propose(store, "NOW", answer)
    assert got["changes"] == {"base:expansion:y1": "0.21"} and got["refused"] == {}
    years = {f"bear:contraction:y{y}" for y in dcf_archetypes.ANCHORS}
    assert set(got["unproposed"]) == years | {"base:expansion:y2"}


def _with(**over: Any) -> Callable[[dict[str, Any]], None]:
    return lambda answer: answer["assumption_records"][0].update(over)


def _no_exit_record(answer: dict[str, Any]) -> None:
    answer["assumption_records"].pop()


def _conflict_with_no_owner_number(answer: dict[str, Any]) -> None:
    answer["owner_conflicts"].append({"input": "beta", "conflict": "x"})


@pytest.mark.parametrize(
    ("spoil", "issue"),
    [
        (_with(confidence="high"), "a judgment anchor cannot carry high confidence"),
        (_with(anchor_class="reported_fact"), "a reported_fact anchor needs the cite"),
        (_with(field="beta"), "record for unknown field 'beta'"),
        (_no_exit_record, "missing record for exit_multiple"),
        (_conflict_with_no_owner_number, "is not a number the owner set"),
    ],
)
def test_a_record_that_breaks_the_contract_stops_the_save(
    tmp_path: Path, spoil: Callable[[dict[str, Any]], None], issue: str
) -> None:
    store = _store(tmp_path, "NOW")
    answer = _answer("NOW", _cite(store, "NOW"), bull__exit_multiple=16)
    spoil(answer)
    got, _ = _propose(store, "NOW", answer)
    assert issue in " | ".join(got["record_issues"]) and got["changes"]
    with pytest.raises(dcf.DcfError, match="cannot be saved"):
        dcf_assume.save(store, "NOW", got, on=kit.ON)


def test_cost_levers_that_already_hold_stock_compensation_cannot_be_saved(tmp_path: Path) -> None:
    store = _store(tmp_path, "NOW")
    heavy = {f"{case}__sales_marketing": [0.48, 0.45, 0.4, 0.3] for case in dcf_drivers.CASES}
    got, _ = _propose(store, "NOW", _answer("NOW", _cite(store, "NOW"), **heavy))
    (issue,) = got["record_issues"]
    assert "stock compensation looks charged twice" in issue


def test_an_owner_number_stays_and_the_disagreement_is_kept(tmp_path: Path) -> None:
    store = _store(tmp_path, "NOW")
    dcf.edit(store, "NOW", {"base:expansion:y1": "0.17"}, on=kit.ON, reason="Weak federal demand")
    store.commit()
    cite = _cite(store, "NOW")
    answer = _answer("NOW", cite, bull__exit_multiple=16)  # gives 0.2 for the owner's 0.17
    answer["owner_conflicts"] = [
        {"input": "base:expansion:y1", "proposed": 0.2, "conflict": "Renewals did not weaken."}
    ]
    got, asked = _propose(store, "NOW", answer)
    assert "base:expansion:y1 = 0.17; the owner's reason: Weak federal demand" in asked
    assert got["changes"] == {"bull:exit_multiple": "16.0"}
    want = {"owner": 0.17, "proposed": "0.2", "conflict": "Renewals did not weaken."}
    assert got["conflicts"] == {"base:expansion:y1": want}
    page = reader.assume_page(store, "NOW", got)
    assert "Disagrees with a number you set" in page and "Renewals did not weaken." in page
    detail = json.loads(dcf_assume.save(store, "NOW", got, on=kit.ON)["detail_json"])
    assert detail["inputs"]["base:expansion:y1"] == 0.17
    assert detail["source"]["assumption_pass"]["owner_conflicts"] == got["conflicts"]
    (kept,) = detail["source"]["overrides"]
    assert (kept["key"], kept["to"]) == ("base:expansion:y1", 0.17)


def test_an_owner_margin_on_the_gaap_basis_is_compared_on_that_basis(tmp_path: Path) -> None:
    """The writer sees and proposes the margin before stock compensation; the run holds GAAP."""
    store = kit.store_for(tmp_path, "ACME")
    kit.evidence(store, "ACME")
    rate = 130 / 950
    inputs = FCFF | {"margin_basis": "gaap", "near_sbc_pct": rate, "terminal_sbc_pct": 0.05}
    kit.saved(store, "ACME", "fcff", inputs)
    dcf.edit(store, "ACME", {"near_op_margin": "0.05"}, on=kit.ON, reason="Test")
    store.commit()
    got, asked = _propose(store, "ACME", assumption_answer(revenue_cite(store)))
    assert f"near_op_margin = {round(0.05 + rate, 10)}" in asked
    held = got["conflicts"]["near_op_margin"]
    assert held["owner"] == 0.05 and float(held["proposed"]) == pytest.approx(0.22 - rate)
    assert "near_op_margin" not in got["changes"]


def test_the_page_shows_a_lever_record_once_below_its_inputs(tmp_path: Path) -> None:
    store = _store(tmp_path, "NOW")
    answer = _answer("NOW", _cite(store, "NOW"), base__expansion=[0.21, 0.19, None, 0.11])
    got, _ = _propose(store, "NOW", answer)
    page = reader.assume_page(store, "NOW", got)
    assert page.count("Buyers could cut seats") == 1 + 16  # the row, and the form's own copy
    assert "No evidence, so the current value stays: base:expansion:y5" in page
    assert "Propose assumptions" in reader.dcf_panel(store, "NOW")


def test_a_driver_run_without_a_spec_is_refused_before_any_call(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "ACME")
    kit.saved(store, "ACME", ENGINE, DOLLARS)
    with pytest.raises(dcf.DcfError, match="needs a spec"):
        _propose(store, "ACME", {})
    assert store.runs("llm_call") == []


def test_context_includes_extra_opex_consensus_eps_and_spec_historical_metrics(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path, "NOW")
    issuer_id = store.issuer_id("NOW")
    assert issuer_id is not None
    doc_id = int(store.documents(issuer_id=issuer_id)[0]["id"])
    store.begin()
    store.ensure_metrics(
        [
            {"key": "fin:research_and_development", "family": "financial", "label": "R&D"},
            {"key": "kpi:NOW:adjusted_fcf", "family": "kpi", "label": "Adjusted FCF"},
        ]
    )
    store.insert_rows(
        "facts",
        [
            {
                "issuer_id": issuer_id,
                "document_id": doc_id,
                "metric_key": "fin:research_and_development",
                "period_end": "2025-12-31",
                "period_type": "FY",
                "value": 2_500_000_000.0,
                "unit": "USD",
                "currency": "USD",
                "dims_json": "{}",
                "kind": "reported",
                "status": "admitted",
            },
            {
                "issuer_id": issuer_id,
                "document_id": doc_id,
                "metric_key": "kpi:NOW:adjusted_fcf",
                "period_end": "2025-12-31",
                "period_type": "FY",
                "value": 3_400_000_000.0,
                "unit": "USD",
                "currency": "USD",
                "dims_json": "{}",
                "kind": "reported",
                "status": "admitted",
            },
        ],
    )
    store.commit()
    base = dcf.latest(store, "NOW")
    assert base is not None
    detail = json.loads(base["detail_json"])
    spec = dcf_drivers.load_spec("NOW")
    assert spec is not None
    ctx = dcf_assume.context(store, "NOW", detail["inputs"], on=kit.ON, spec=spec)
    assert "fin:research_and_development FY 2025-12-31" in ctx
    assert "consensus EPS 2026-12-31:" in ctx and "consensus EPS 2027-12-31:" in ctx
    assert "3,400,000,000" in ctx and "e+" not in ctx


def test_save_blocks_and_rolls_back_when_dcf_gate_has_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kernel import dcf_check

    store = _store(tmp_path, "NOW")
    before = dcf.latest(store, "NOW")
    assert before is not None
    answer = _answer("NOW", _cite(store, "NOW"), base__expansion=[0.21, 0.19, 0.15, 0.11])
    got, _ = _propose(store, "NOW", answer)
    blocked = dcf_check.Report((dcf_check.Finding("M1", "block", ("run:outputs",), "broken"),))

    def fake_check(*_a: object, **_kw: object) -> dcf_check.Report:
        return blocked

    monkeypatch.setattr(dcf_check, "check_run", fake_check)
    # Also verify savepoint rollback works inside a caller-owned outer transaction
    store.begin()
    with pytest.raises(dcf.DcfError, match="blocked by DCF gate"):
        dcf_assume.save(store, "NOW", got, on=kit.ON)
    store.commit()
    after = dcf.latest(store, "NOW")
    assert after is not None and int(after["id"]) == int(before["id"])


def test_review_mode_two_pass_diagnostics_non_monotonic_and_save(tmp_path: Path) -> None:
    store = _store(tmp_path, "NOW")
    cite = _cite(store, "NOW")
    # Pass 1 has a sharp V-shaped Bear expansion typo [0.22, 0.10, 0.20, 0.08]
    p1 = _answer(
        "NOW",
        cite,
        bear__expansion=[0.22, 0.10, 0.20, 0.08],
        base__expansion=[0.21, 0.19, 0.15, 0.11],
    )
    # Pass 2 fixes the V-shaped typo monotonically and explains any remaining review flags
    p2 = _answer(
        "NOW",
        cite,
        bear__expansion=[0.22, 0.18, 0.14, 0.08],
        base__expansion=[0.21, 0.19, 0.15, 0.11],
    )
    p2["revision_reason"] = "Smoothed accidental V-shaped bear expansion anchor path."
    p2["review_reasons"] = {
        "implied_g": "Exit multiple reflects mature software cash conversion.",
        "fade_check": "Exit multiple sits modestly outside default fade band due to recurring durability.",
        "cross_check_gap": "Perpetuity cross-check diverges because near-term expansion outpaces fade.",
        "bear_implied_g_above_base": "Bear margin compression lowers Y10 FCF base.",
        "implied_q4": "Q4 seasonality lifts billings and margin.",
        "wc_sanity": "Working capital ratios reflect latest quarter.",
        "negative_cash_floor": "Revolving credit covers peak capex.",
    }
    prompts: list[str] = []
    replies = [json.dumps(p1), json.dumps(p2)]

    def fake(prompt: str) -> llm.Completion:
        prompts.append(prompt)
        return llm.Completion(text=replies.pop(0), model="gemini-4-neon-high")

    got = dcf_assume.propose(store, "NOW", on=kit.ON, complete=fake, review=True)
    assert len(prompts) == 2
    assert '"price":' not in prompts[0]  # Pass 1 is blind to live price
    assert "non_monotonic_levers" in prompts[1] and "non_monotonic_lever" in prompts[1]
    assert "base_min_cash" in prompts[1] and "largest_judgments_per_share" in prompts[1]
    assert got["audit"]["revised_levers"] == ["bear:expansion:y2", "bear:expansion:y5"]
    assert got["record_issues"] == [] and got["withheld"] == {}
    assert "non_monotonic_levers" not in got["diagnostics"]
    row = dcf_assume.save(store, "NOW", got, on=kit.ON)
    saved_ap = json.loads(row["detail_json"])["source"]["assumption_pass"]
    assert saved_ap["diagnostics"]["base_value_per_share"] > 0
    assert saved_ap["audit"]["revision_reason"] == p2["revision_reason"]


def test_review_mode_repairs_withheld_prose_and_record_preserving_levers(tmp_path: Path) -> None:
    store = _store(tmp_path, "NOW")
    cite = _cite(store, "NOW")
    p1 = _answer("NOW", cite, base__expansion=[0.21, 0.19, 0.15, 0.11])
    # Pass 2 deliberately embeds a mismatched number next to a real cite in BOTH narrative & a record
    p2 = _answer("NOW", cite, base__expansion=[0.21, 0.19, 0.15, 0.11])
    p2["revision_reason"] = None
    p2["narrative"] = f"Revenue was $999,999 million {cite}. Expansion carries the growth."
    p2["assumption_records"][0]["anchor"] = f"Reported revenue was $888,888 million {cite}."
    p2["review_reasons"] = {
        "implied_g": "Exit multiple reflects mature software cash conversion.",
        "fade_check": "Exit multiple sits modestly outside default fade band.",
        "cross_check_gap": "Perpetuity cross-check diverges due to growth duration.",
        "bear_implied_g_above_base": "Bear margin compression lowers Y10 FCF base.",
        "implied_q4": "Q4 seasonality lifts billings and margin.",
        "wc_sanity": "Working capital ratios reflect latest quarter.",
        "negative_cash_floor": "Revolving credit covers peak capex.",
    }
    repair = {
        "narrative": f"Revenue was $950 million {cite}. Expansion carries the growth.",
        "reasoning": p2["reasoning"],
        "consensus_comparison": p2["consensus_comparison"],
        "review_reasons": p2["review_reasons"],
        "repaired_records": [
            {
                **p2["assumption_records"][0],
                "anchor": f"Revenue was $950 million {cite}. Expansion is inferred from renewals.",
            }
        ],
    }
    prompts: list[str] = []
    replies = [json.dumps(p1), json.dumps(p2), json.dumps(repair)]

    def fake(prompt: str) -> llm.Completion:
        prompts.append(prompt)
        return llm.Completion(text=replies.pop(0), model="gemini-4-neon-high")

    got = dcf_assume.propose(store, "NOW", on=kit.ON, complete=fake, review=True)
    assert len(prompts) == 3  # Pass 1 + Pass 2 + 1-shot text-only repair
    assert "withheld_records" in prompts[2] and "figure_not_in_cited_source" in prompts[2]
    assert got["withheld"] == {}
    assert all("withheld" not in rec for rec in got["why"].values())
    assert got["record_issues"] == []
    # Numeric levers preserved identically
    assert got["changes"]["base:expansion:y1"] == "0.21"
    assert got["changes"]["base:expansion:y10"] == "0.11"


def test_review_mode_hides_owner_price_preserves_carried_reasons_and_blocks_unexplained_flags(
    tmp_path: Path,
) -> None:
    store = kit.store_for(tmp_path, "NOW")
    kit.evidence(store, "NOW")
    kit.saved(
        store,
        "NOW",
        ENGINE,
        MODELS["NOW"] | {"price": 123.45},
        source={
            "reasons": {"ytd:operating_cash_flow_m": "Q3 10-Q CFO line."},
            "overrides": [{"key": "price", "to": 123.45, "reason": "Owner test price 123.45"}],
        },
    )
    cite = _cite(store, "NOW")
    p1 = _answer(
        "NOW",
        cite,
        bear__expansion=[0.22, 0.10, 0.20, 0.08],
        base__expansion=[0.21, 0.19, 0.15, 0.11],
    )
    p2 = _answer(
        "NOW",
        cite,
        bear__expansion=[0.22, 0.18, 0.14, 0.08],
        base__expansion=[0.21, 0.19, 0.15, 0.11],
    )
    p2["revision_reason"] = "Smoothed V-shaped bear expansion anchor path."
    p2["review_reasons"] = {
        "implied_g": "Mature software cash conversion.",
        "fade_check": "Recurring durability.",
        "cross_check_gap": "Near-term expansion outpaces fade.",
        "bear_implied_g_above_base": "Bear margin compression lowers Y10 FCF base.",
        "implied_q4": "Q4 seasonality.",
        "wc_sanity": "Working capital ratios reflect latest quarter.",
        "negative_cash_floor": "Revolving credit covers peak capex.",
    }
    prompts: list[str] = []
    replies = [json.dumps(p1), json.dumps(p2)]

    def fake(prompt: str) -> llm.Completion:
        prompts.append(prompt)
        return llm.Completion(text=replies.pop(0), model="gemini-4-neon-high")

    got = dcf_assume.propose(store, "NOW", on=kit.ON, complete=fake, review=True)
    # P0 #1: owner-set price must not leak into blind Pass 1
    assert "123.45" not in prompts[0]
    # P0 #3: carried source.reasons survive save alongside synced reasons
    row = dcf_assume.save(store, "NOW", got, on=kit.ON)
    saved_reasons: dict[str, Any] = json.loads(row["detail_json"])["source"].get("reasons") or {}
    assert saved_reasons.get("ytd:operating_cash_flow_m") == "Q3 10-Q CFO line."
    # P1 #6: save() blocks if open review_flags lack explanations
    bad_prop: dict[str, Any] = {
        **got,
        "from_run": f"[s:{row['id']}]",
        "review_flags": ["implied_g"],
        "review_reasons": {},
    }
    with pytest.raises(dcf.DcfError, match="open REVIEW flags lack explanations"):
        dcf_assume.save(store, "NOW", bad_prop, on=kit.ON)


def test_fcff_repair_matches_response_field_names_and_rejects_worse_repair(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "ACME")
    kit.evidence(store, "ACME")
    kit.saved(store, "ACME", "fcff", FCFF)
    cite = revenue_cite(store)
    p1 = assumption_answer(cite)
    p2 = assumption_answer(cite)
    p2["revision_reason"] = None
    p2["review_reasons"] = {
        "implied_g": "Steady state.",
        "fade_check": "Durability.",
        "cross_check_gap": "Growth fade.",
        "bear_implied_g_above_base": "Bear base.",
        "implied_q4": "Seasonality.",
        "wc_sanity": "Working capital.",
        "negative_cash_floor": "Cash flow.",
    }
    # Deliberately break the segments.Core.near_term_growth record citation (FCFF mapped key != field name)
    p2["assumption_records"][0]["anchor"] = f"Reported revenue was $999,999 million {cite}."
    repaired = {
        "narrative": p2["narrative"],
        "reasoning": p2["reasoning"],
        "consensus_comparison": p2["consensus_comparison"],
        "review_reasons": p2["review_reasons"],
        "revision_reason": None,
        "repaired_records": [
            {
                **p2["assumption_records"][0],
                "anchor_class": "judgment",  # must be ignored by text-only merge!
                "anchor": f"Revenue was $950 million {cite}. Near-term growth reflects demand.",
            }
        ],
    }
    prompts: list[str] = []
    replies = [json.dumps(p1), json.dumps(p2), json.dumps(repaired)]

    def fake(prompt: str) -> llm.Completion:
        prompts.append(prompt)
        return llm.Completion(text=replies.pop(0), model="gemini-4-neon-high")

    got = dcf_assume.propose(store, "ACME", on=kit.ON, complete=fake, review=True)
    assert len(prompts) == 3
    assert "segments.Core.near_term_growth" in prompts[2]
    assert "withheld" not in got["why"]["seg:Core:near"]
    # Text-only merge preserves original anchor_class metadata
    assert (
        got["why"]["seg:Core:near"]["anchor_class"] == p2["assumption_records"][0]["anchor_class"]
    )
