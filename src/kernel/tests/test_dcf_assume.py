"""The assumption pass on both model types: the live writer skill, the margin basis each task
states, the levers of a spec, the bounds, the record rules and the owner's own numbers. Every
answer is synthetic: no test calls a model."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from kernel import dcf, dcf_archetypes, dcf_assume, dcf_check, dcf_drivers, llm, loop, reader
from kernel.store import KernelStore
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests.dcf_synthetic import ACV, ACV_CORE, FCFF, PLATFORM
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
    for asked in (fcff, driver):
        assert "Python also stores and renders a factual summary beside your text" in asked
        assert "Still write every item the skill asks for" in asked  # the judge reads the text
        assert '"excluded_peers": {}' in asked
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
    cite = revenue_cite(store)
    ans = assumption_answer(cite, narrative=f"Revenue was $950 million {cite}. Growth fades.")
    for rec in ans["assumption_records"]:
        rec["anchor"] = f"FY2025 revenue was $950 million {cite}."
    got, asked = _propose(store, "ACME", ans)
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
            {"key": "fin:sga", "family": "financial", "label": "SG&A"},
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
                "metric_key": "fin:sga",
                "period_end": "2025-12-31",
                "period_type": "FY",
                "value": 1_800_000_000.0,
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
    assert "fin:sga FY 2025-12-31" in ctx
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
    replies = [json.dumps(p1), json.dumps(p2), json.dumps(p2)]

    def fake(prompt: str) -> llm.Completion:
        prompts.append(prompt)
        return llm.Completion(text=replies.pop(0), model="gemini-4-neon-high")

    got = dcf_assume.propose(store, "NOW", on=kit.ON, complete=fake, review=True)
    assert len(prompts) == 3  # Pass 1, Pass 2, and post-Pass-2 gate repair (X3 escalate)
    assert '"price":' not in prompts[0]  # Pass 1 is blind to live price
    assert "non_monotonic_levers" in prompts[1] and "non_monotonic_lever" in prompts[1]
    assert "base_min_cash" in prompts[1] and "largest_judgments_per_share" in prompts[1]
    rules = prompts[1].partition("<pass1_proposal>")[0]
    assert "Python also stores and renders a factual summary" in rules
    assert 'Lead "narrative" and "reasoning" with rank 1' in rules and "state both ends" in rules
    assert "Advisory: Pass 1 does not discuss these peers: CRM (18x" in rules
    assert got["audit"]["revised_levers"] == ["bear:expansion:y2", "bear:expansion:y5"]
    assert got["record_issues"] == [] and got["withheld"] == {}
    assert "non_monotonic_levers" not in got["diagnostics"]
    assert got["audit"]["before_preview"]["bear"] != got["preview"]["bear"]
    assert got["assumption_pass"]["facts_summary"]["headline"]["bear"] == got["preview"]["bear"]
    row = dcf_assume.save(store, "NOW", got, on=kit.ON)
    saved_ap = json.loads(row["detail_json"])["source"]["assumption_pass"]
    assert saved_ap["diagnostics"]["base_value_per_share"] > 0
    assert saved_ap["audit"]["revision_reason"] == p2["revision_reason"]


def test_save_fails_closed_on_withheld_prose_records_and_foreign_issuer_cites(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path, "NOW")
    cite = _cite(store, "NOW")
    # 1. Withheld narrative & record in propose() populate record_issues and block save()
    bad = _answer("NOW", cite, base__expansion=[0.21, 0.19, 0.15, 0.11])
    bad["narrative"] = f"Revenue was $999,999 million {cite}. Expansion carries the growth."
    bad["assumption_records"][0]["anchor"] = f"Reported revenue was $888,888 million {cite}."
    got, _ = _propose(store, "NOW", bad)
    assert "narrative" in got["withheld"]
    assert "withheld" in got["why"][bad["assumption_records"][0]["field"]]
    assert any("narrative: withheld" in i for i in got["record_issues"])
    with pytest.raises(dcf.DcfError, match="cannot be saved"):
        dcf_assume.save(store, "NOW", got, on=kit.ON)
    # Even if a caller strips record_issues, save() still fails closed on withheld prose/records
    tampered: dict[str, Any] = {**got, "record_issues": []}
    with pytest.raises(dcf.DcfError, match="withheld"):
        dcf_assume.save(store, "NOW", tampered, on=kit.ON)
    tampered_rec: dict[str, Any] = {
        **got,
        "record_issues": [],
        "withheld": {},
        "prose": {**got["prose"], "narrative": f"Revenue was $950 million {cite}."},
    }
    with pytest.raises(dcf.DcfError, match="withheld or incomplete records"):
        dcf_assume.save(store, "NOW", tampered_rec, on=kit.ON)
    # Stripping required records (empty why or omitting a required lever) or prose fails closed
    clean_got, _ = _propose(
        store, "NOW", _answer("NOW", cite, base__expansion=[0.21, 0.19, 0.15, 0.11])
    )
    with pytest.raises(dcf.DcfError, match="missing required records"):
        dcf_assume.save(store, "NOW", {**clean_got, "why": {}}, on=kit.ON)
    partial_why = {k: v for k, v in clean_got["why"].items() if k != "expansion"}
    with pytest.raises(dcf.DcfError, match="missing required records"):
        dcf_assume.save(store, "NOW", {**clean_got, "why": partial_why}, on=kit.ON)
    stripped_prose = {k: v for k, v in clean_got.items() if k not in ("prose", "withheld", "model")}
    with pytest.raises(dcf.DcfError, match="missing required prose"):
        dcf_assume.save(store, "NOW", stripped_prose, on=kit.ON)

    # 2. Foreign-issuer fact cited in NOW prose is blocked by issuer_id in _gate()
    other_id = store.insert_one(
        "issuers", {"ticker": "OTHER", "list_type": "watchlist", "name": "Other Corp"}
    )
    other_doc = store.insert_one(
        "documents", {"issuer_id": other_id, "kind": "sec_annual_report", "source": "sec_edgar"}
    )
    foreign_fid = store.insert_one(
        "facts",
        {
            "issuer_id": other_id,
            "document_id": other_doc,
            "metric_key": "fin:revenue",
            "period_end": "2025-12-31",
            "period_type": "FY",
            "value": 500_000_000.0,
            "unit": "USD",
            "currency": "USD",
            "dims_json": "{}",
            "kind": "reported",
            "status": "admitted",
        },
    )
    store.commit()
    foreign_ans = _answer("NOW", cite, base__expansion=[0.21, 0.19, 0.15, 0.11])
    foreign_ans["narrative"] = f"Revenue was $500 million [f:{foreign_fid}]."
    got_foreign, _ = _propose(store, "NOW", foreign_ans)
    assert "narrative" in got_foreign["withheld"]
    assert "issuer_mismatch" in got_foreign["withheld"]["narrative"][0]["reason"]
    with pytest.raises(dcf.DcfError, match="cannot be saved"):
        dcf_assume.save(store, "NOW", got_foreign, on=kit.ON)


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
            "reasons": {
                "ytd:operating_cash_flow_m": "Q3 10-Q CFO line.",
                "cash_yield": "Treasury ladder yield.",
            },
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
        "class_check": "Growth class reflects durable expansion.",
    }
    prompts: list[str] = []
    replies = [json.dumps(p1), json.dumps(p2), json.dumps(p2)]

    def fake(prompt: str) -> llm.Completion:
        prompts.append(prompt)
        return llm.Completion(text=replies.pop(0), model="gemini-4-neon-high")

    got = dcf_assume.propose(store, "NOW", on=kit.ON, complete=fake, review=True)
    # P0 #1: owner-set price must not leak into blind Pass 1
    assert "123.45" not in prompts[0]
    # Top-level prompt_sha256 matches Pass 2 (same pass as out["model"])
    assert got["prompt_sha256"] == got["audit"]["passes"]["pass2"]["prompt_sha256"]
    assert got["model"] == got["audit"]["passes"]["pass2"]["model"]
    # P0 #3: carried source.reasons survive save alongside synced reasons (stale YTD CFO is auto-refreshed)
    row = dcf_assume.save(store, "NOW", got, on=kit.ON)
    saved_reasons: dict[str, Any] = json.loads(row["detail_json"])["source"].get("reasons") or {}
    assert str(saved_reasons.get("ytd:operating_cash_flow_m") or "").startswith(
        "Refreshed from admitted 3Q YTD filing facts ("
    )
    assert saved_reasons.get("cash_yield") == "Treasury ladder yield."
    # P1 #6: save() blocks if open review_flags lack explanations
    bad_prop: dict[str, Any] = {
        **got,
        "from_run": f"[s:{row['id']}]",
        "review_flags": ["implied_g"],
        "review_reasons": {},
    }
    with pytest.raises(dcf.DcfError, match="open REVIEW flags lack explanations"):
        dcf_assume.save(store, "NOW", bad_prop, on=kit.ON)


def test_review_mode_propagates_top_level_price_cite_and_interpolates_stale_non_anchor_years(
    tmp_path: Path,
) -> None:
    store = kit.store_for(tmp_path, "NOW")
    kit.evidence(store, "NOW")
    # Seed a run with a stale price, a stale bear:expansion:y3 cliff, an owner-set bull:expansion:y3,
    # and an owner-set bear:expansion:y5 anchor (interpolation must target owner's y5, not rejected LLM y5!)
    seeded = MODELS["NOW"] | {
        "price": 100.0,
        "bear:expansion:y3": 0.01,
        "bear:expansion:y5": 0.15,
        "bull:expansion:y3": 0.25,
    }
    kit.saved(
        store,
        "NOW",
        ENGINE,
        seeded,
        source={
            "overrides": [
                {"key": "bull:expansion:y3", "to": 0.25, "reason": "Owner y3"},
                {"key": "bear:expansion:y5", "to": 0.15, "reason": "Owner y5"},
            ]
        },
    )
    cite = _cite(store, "NOW")
    p1 = _answer(
        "NOW",
        cite,
        bear__expansion=[0.20, 0.18, 0.06, 0.04],
        base__expansion=[0.21, 0.19, 0.15, 0.11],
        bull__expansion=[0.28, 0.26, 0.20, 0.14],
    )
    p2 = {
        **p1,
        "revision_reason": None,
        "review_reasons": {
            "implied_g": "Cash conversion.",
            "fade_check": "Durability.",
            "cross_check_gap": "Growth fade.",
            "bear_implied_g_above_base": "Bear base.",
            "implied_q4": "Seasonality.",
            "wc_sanity": "Working capital.",
            "negative_cash_floor": "Cash floor.",
            "class_check": "Growth class.",
        },
    }
    replies = [json.dumps(p1), json.dumps(p2), json.dumps(p2)]
    got = dcf_assume.propose(
        store,
        "NOW",
        on=kit.ON,
        complete=lambda _p: llm.Completion(text=replies.pop(0), model="gemini-4-neon-high"),
        review=True,
    )
    # Stale bear:expansion:y3 linearly interpolated between y2=0.18 and owner-held y5=0.15 -> 0.17
    # (NOT 0.14 toward the rejected LLM proposal 0.06!)
    assert float(got["changes"]["bear:expansion:y3"]) == pytest.approx(0.17)
    assert "bear:expansion:y5" in got["conflicts"] and "bear:expansion:y5" not in got["changes"]
    # Owner-overridden bull:expansion:y3 stays untouched (no spurious change or conflict)
    assert "bull:expansion:y3" not in got["changes"]
    assert "bull:expansion:y3" not in got["conflicts"]
    assert got.get("sync_price_cite")
    row = dcf_assume.save(store, "NOW", got, on=kit.ON)
    detail = json.loads(row["detail_json"])
    assert detail["price_cite"] == got["sync_price_cite"]
    assert detail["inputs"]["bear:expansion:y3"] == pytest.approx(0.17)
    assert detail["inputs"]["bear:expansion:y5"] == pytest.approx(0.15)
    assert detail["inputs"]["bull:expansion:y3"] == pytest.approx(0.25)

    # Edge cases on non-anchor interpolation:
    # (a) refused y10 still interpolates (y2, y5) and (y5, kept y10) cleanly
    # (b) all-null / unchanged anchors preserve deliberate non-linear y3/y4 untouched
    edge_store = kit.store_for(tmp_path / "interp_edges", "NOW")
    kit.evidence(edge_store, "NOW")
    edge_inputs = (
        MODELS["NOW"]
        | {
            "bear:expansion:y3": 0.01,  # stale cliff whose y2/y5 will change while y10 is refused
            "base:expansion:y3": 0.145,  # deliberate non-linear y3 whose y2/y5 are unproposed (null)
            "bull:expansion:y3": 0.175,  # deliberate monotonic curvature y3 (in [0.16, 0.20]) whose y2/y5 are unchanged
            "bull:contraction:y3": 0.50,  # out-of-band non-monotonic cliff whose y2/y5 are unchanged
        }
    )
    kit.saved(
        edge_store,
        "NOW",
        ENGINE,
        edge_inputs,
        source={
            "missing_facts": {
                "the parts of the $88.11 step from the earlier run": "Old run bridge note.",
                "short_term_investments": "Not disclosed separately.",
            }
        },
    )
    edge_cite = _cite(edge_store, "NOW")
    edge_ans = _answer(
        "NOW",
        edge_cite,
        bear__expansion=[0.20, 0.18, 0.12, 99.0],  # y10=99.0 refused out of bounds
        base__expansion=[None, None, None, None],  # all null (unproposed)
    )
    edge_got, edge_prompt = _propose(edge_store, "NOW", edge_ans)
    assert "bear:expansion:y10" in edge_got["refused"]
    assert float(edge_got["changes"]["bear:expansion:y3"]) == pytest.approx(0.16)
    assert "base:expansion:y3" not in edge_got["changes"]
    assert "bull:expansion:y3" not in edge_got["changes"]
    # Out-of-band non-monotonic cliff (0.50 outside [y2, y5]) is healed even when endpoints match
    assert "bull:contraction:y3" in edge_got["changes"]
    # Stale prose missing_facts note from superseded run is filtered out of context & pruned on save
    assert "$88.11 step" not in edge_prompt
    assert "short_term_investments" in edge_prompt
    saved_edge = dcf_assume.save(edge_store, "NOW", edge_got, on=kit.ON)
    saved_mf: dict[str, Any] = (
        json.loads(saved_edge["detail_json"])["source"].get("missing_facts") or {}
    )
    assert saved_mf == {"short_term_investments": "Not disclosed separately."}
    edge_store.close()


def test_diagnostics_adr_fx_ev_ebitda_implied_exit_pe_fx_consensus_and_terminal_notes(
    tmp_path: Path,
) -> None:
    from kernel import dcf_diagnostics

    # Build a TSM-like ADR/TWD run: adr_ratio=5, fx_to_usd=1/32, strategic_investments_m=2000
    store = kit.store_for(tmp_path, "ADRT")
    iid = store.issuer_id("ADRT")
    assert iid is not None
    doc_id = store.insert_one(
        "documents", {"issuer_id": iid, "kind": "sec_annual_report", "source": "sec_edgar"}
    )
    store.ensure_metrics([{"key": "fin:revenue", "family": "financial", "label": "Revenue"}])
    store.insert_rows(
        "facts",
        [
            {
                "issuer_id": iid,
                "document_id": doc_id,
                "metric_key": "fin:revenue",
                "period_end": "2025-12-31",
                "period_type": "FY",
                "value": 30_000_000_000.0,
                "unit": "TWD",
                "currency": "TWD",
                "dims_json": "{}",
                "kind": "reported",
                "status": "admitted",
            }
        ],
    )
    # Seed FX rate TWDUSD = 1/32, NYSE ADR price = $200, and USD consensus for FY2026
    store.add_series(
        [
            {
                "series_key": "fx:TWDUSD",
                "ticker": "FX",
                "kind": "fx",
                "observed_on": kit.ON,
                "period_end": None,
                "value": 1.0 / 32.0,
                "unit": "USD",
                "currency": "USD",
                "publisher": "test",
                "detail_json": "{}",
                "captured_at": "2026-11-20T00:00:00Z",
                "supersedes_id": None,
            },
            {
                "series_key": "price:ADRT",
                "ticker": "ADRT",
                "kind": "price",
                "observed_on": kit.ON,
                "period_end": None,
                "value": 200.0,
                "unit": "USD",
                "currency": "USD",
                "publisher": "test",
                "detail_json": "{}",
                "captured_at": "2026-11-20T00:00:00Z",
                "supersedes_id": None,
            },
            {
                "series_key": "consensus:ADRT:revenue:2026-12-31",
                "ticker": "ADRT",
                "kind": "consensus",
                "observed_on": kit.ON,
                "period_end": "2026-12-31",
                "value": 1_000_000_000.0,  # $1,000M USD
                "unit": "USD",
                "currency": "USD",
                "publisher": "test",
                "detail_json": "{}",
                "captured_at": "2026-11-20T00:00:00Z",
                "supersedes_id": None,
            },
            {
                "series_key": "consensus:ADRT:eps:2026-12-31",
                "ticker": "ADRT",
                "kind": "consensus",
                "observed_on": kit.ON,
                "period_end": "2026-12-31",
                "value": 6.25,  # $6.25 USD per ADR
                "unit": "per_share",
                "currency": "USD",
                "publisher": "test",
                "detail_json": "{}",
                "captured_at": "2026-11-20T00:00:00Z",
                "supersedes_id": None,
            },
        ]
    )
    store.commit()
    twd_inputs = {
        **DOLLARS,
        "price": 200.0,
        "adr_ratio": 5.0,
        "fx_to_usd": 1.0 / 32.0,
        "diluted_shares_m": 100.0,
        "basic_shares_m": 98.0,
        "cash_m": 10_000.0,
        "strategic_investments_m": 2_000.0,
        "total_debt_m": 4_000.0,
        "company_class": "mature",  # forces class_check == REVIEW if growth > rf + room
    }
    # Scale ACV opening figures up to TWD millions (~32x) so EBITDA & revenue are in TWD
    for k in (
        "open:core_acv_m",
        "open:overlay_acv_m",
        "open:revenue_m",
        "open:ppe_m",
        "open:receivables_m",
        "open:deferred_revenue_m",
    ):
        if k in twd_inputs:
            twd_inputs[k] = float(twd_inputs[k]) * 32.0
    row = dcf.save(
        store,
        "ADRT",
        ENGINE,
        twd_inputs,
        on=kit.ON,
        source={"kind": "test"},
    )
    preview = dcf.edit(store, "ADRT", {}, on=kit.ON, preview=True)
    assert isinstance(preview, dict)
    diag, flags = dcf_diagnostics.compute(
        store, "ADRT", ENGINE, row, preview["inputs"], preview, None, kit.ON
    )
    # 1. ADR/FX current_ev_ebitda uses local_price = 200 / (5/32) = 1280 TWD & strategic_investments
    y1_ebitda = float(preview["outputs"]["rows"][0]["ebitda"])
    expected_ev = (200.0 / (5.0 / 32.0)) * 100.0 + 4_000.0 - 10_000.0 - 2_000.0
    assert diag["current_ev_ebitda"]["y1"] == pytest.approx(round(expected_ev / y1_ebitda, 2))
    # 2. implied_exit_pe uses Option B paid-out GAAP net income (opening cash/debt, not retained cash)
    for h_key, row_idx in (("5", 4), ("10", 9)):
        r_h = preview["outputs"]["rows"][row_idx]
        ex_eq = preview["outputs"]["exit"]["base"][h_key]["exit_equity_m"]
        tax_keep = 1.0 - float(r_h["tax_rate"])
        paid_out_ni = (
            float(r_h["ebit"])
            + float(twd_inputs["cash_m"]) * float(twd_inputs.get("cash_yield", 0.0))
            - float(twd_inputs["total_debt_m"]) * float(twd_inputs.get("cost_of_debt", 0.0))
        ) * tax_keep
        assert diag["exit_by_case"]["base"][h_key]["implied_exit_pe"] == pytest.approx(
            round(float(ex_eq) / paid_out_ni, 2)
        )
        assert diag["exit_by_case"]["base"][h_key]["implied_exit_pe_basis"] == (
            "paid_out_gaap_post_sbc"
        )
    assert diag["largest_judgments_per_share"][0]["rank"] == 1
    assert diag["upside_per_share"] == pytest.approx(round(diag["base_value_per_share"] - 200.0, 2))
    # Mature uses perpetuity (no exit_multiple judgment); growth uses exit_multiple and populates ratio
    growth_preview = dcf.edit(store, "ADRT", {"company_class": "growth"}, on=kit.ON, preview=True)
    assert isinstance(growth_preview, dict)
    growth_diag, _ = dcf_diagnostics.compute(
        store, "ADRT", ENGINE, row, growth_preview["inputs"], growth_preview, None, kit.ON
    )
    assert isinstance(growth_diag.get("upside_to_exit_multiple_ratio"), float)
    # Year-10 paid-out implied P/E must be strictly higher than retained-cash P/E when cash accumulates
    r10 = preview["outputs"]["rows"][9]
    retained_ni_y10 = float(r10["ebit"]) * (1.0 - float(r10["tax_rate"])) + (
        float(r10["owner_fcf"]) - float(r10["owner_ufcf"])
    )
    assert retained_ni_y10 > 0
    ex_eq_y10 = float(preview["outputs"]["exit"]["base"]["10"]["exit_equity_m"])
    assert diag["exit_by_case"]["base"]["10"]["implied_exit_pe"] > round(
        ex_eq_y10 / retained_ni_y10, 2
    )
    # 3. consensus_vs_model converts TWD model revenue & ordinary EPS -> USD & USD/ADR
    by_measure = {c["measure"]: c for c in diag["consensus_vs_model"] if c["year"] == 1}
    y1_rev_usd = float(preview["outputs"]["rows"][0]["revenue"]) / 32.0
    assert by_measure["revenue"]["currency"] == "USD"
    assert by_measure["revenue"]["model"] == pytest.approx(round(y1_rev_usd, 2))
    assert by_measure["revenue"]["consensus"] == pytest.approx(1_000.0)
    assert by_measure["revenue"]["gap_pct"] == pytest.approx(
        round((y1_rev_usd - 1_000.0) / 1_000.0, 4)
    )
    y1_eps_usd_adr = float(preview["outputs"]["rows"][0]["non_gaap_eps"]) * 5.0 / 32.0
    assert by_measure["non_gaap_eps"]["model"] == pytest.approx(round(y1_eps_usd_adr, 2))
    assert by_measure["non_gaap_eps"]["consensus"] == pytest.approx(6.25)
    assert by_measure["non_gaap_eps"]["gap_pct"] == pytest.approx(
        round((y1_eps_usd_adr - 6.25) / 6.25, 4)
    )
    assert "gaap_eps" in by_measure
    # 4. terminal_checks surfaces ronic, cross_check_formula, and class_check REVIEW flag
    tc = diag["terminal_checks"]
    assert "Year-10 NOPAT" in tc["cross_check_formula"]
    assert tc["ronic"] == pytest.approx(0.30)
    if preview["outputs"].get("class_check") == "REVIEW":
        assert "class_check" in flags
    # 5. preview attaches history so W4 matches check_run() identically (no fy_0 vs y1_rev drift)
    assert "history" in preview
    from kernel import dcf_check

    saved_w4 = [str(f) for f in dcf_check.check_run(store, row).flags if f.id == "W4"]
    assert diag.get("wc_flags", []) == saved_w4
    # Verify _needs_prose_reconcile detects stale Pass-1 dollar quote and missing review_flags
    assert dcf_assume._needs_prose_reconcile(  # pyright: ignore[reportPrivateUsage]
        {"narrative": "Base value is $302.31.", "review_reasons": {"fade_check": "ok"}},
        {"base": 302.31},
        {"base": 285.00},
        ["fade_check"],
    )
    assert dcf_assume._needs_prose_reconcile(  # pyright: ignore[reportPrivateUsage]
        {"narrative": "Qualitative.", "review_reasons": {}},
        {"base": 302.31},
        {"base": 302.31},
        ["fade_check"],
    )
    assert not dcf_assume._needs_prose_reconcile(  # pyright: ignore[reportPrivateUsage]
        {"narrative": "Qualitative.", "review_reasons": {"fade_check": "ok"}},
        {"base": 302.31},
        {"base": 285.00},
        ["fade_check"],
    )
    store.close()

    # 6. USD-reporting foreign ADR (rep_ccy == USD, cons_ccy == USD, adr_ratio=4.0) still scales EPS by adr_ratio
    usd_adr_store = kit.store_for(tmp_path / "usd_adr", "ADRU")
    usd_adr_store.add_series(
        [
            {
                "series_key": "price:ADRU",
                "ticker": "ADRU",
                "kind": "price",
                "observed_on": kit.ON,
                "period_end": None,
                "value": 200.0,
                "unit": "USD",
                "currency": "USD",
                "publisher": "test",
                "detail_json": "{}",
                "captured_at": "2026-11-20T00:00:00Z",
                "supersedes_id": None,
            },
            {
                "series_key": "consensus:ADRU:eps:2026-12-31",
                "ticker": "ADRU",
                "kind": "consensus",
                "observed_on": kit.ON,
                "period_end": "2026-12-31",
                "value": 10.0,
                "unit": "per_share",
                "currency": "USD",
                "publisher": "test",
                "detail_json": "{}",
                "captured_at": "2026-11-20T00:00:00Z",
                "supersedes_id": None,
            },
        ]
    )
    usd_adr_store.commit()
    usd_adr_inputs = {**DOLLARS, "price": 200.0, "adr_ratio": 4.0, "fx_to_usd": 1.0}
    usd_row = dcf.save(
        usd_adr_store, "ADRU", ENGINE, usd_adr_inputs, on=kit.ON, source={"kind": "test"}
    )
    usd_prv = dcf.edit(usd_adr_store, "ADRU", {}, on=kit.ON, preview=True)
    assert isinstance(usd_prv, dict)
    usd_diag, _ = dcf_diagnostics.compute(
        usd_adr_store, "ADRU", ENGINE, usd_row, usd_prv["inputs"], usd_prv, None, kit.ON
    )
    usd_eps = next(
        c
        for c in usd_diag["consensus_vs_model"]
        if c["year"] == 1 and c["measure"] == "non_gaap_eps"
    )
    want_eps = float(usd_prv["outputs"]["rows"][0]["non_gaap_eps"]) * 4.0
    assert usd_eps["model"] == pytest.approx(round(want_eps, 2))
    assert usd_eps["gap_pct"] == pytest.approx(round((want_eps - 10.0) / 10.0, 4))
    usd_adr_store.close()


def _add_series(
    store: KernelStore,
    key: str,
    kind: str,
    value: float,
    *,
    end: str | None = None,
    currency: str = "USD",
) -> str:
    (sid,) = store.add_series(
        [
            {
                "series_key": key,
                "ticker": key.split(":")[1],
                "kind": kind,
                "value": value,
                "observed_on": kit.ON,
                "period_end": end,
                "currency": currency,
                "unit": {"consensus": "per_share", "price": "USD", "valuation": "x"}[kind],
                "publisher": "test",
                "captured_at": f"{kit.ON}T01:00:00Z",
            }
        ]
    )
    store.commit()
    return f"[s:{sid}]"


def _add_fact(store: KernelStore, ticker: str, metric: str, value: float, **more: Any) -> str:
    store.ensure_metrics([{"key": metric, "label": metric, "family": "financial"}])
    store.insert_rows(
        "facts",
        [
            {
                "issuer_id": store.issuer_id(ticker),
                "document_id": 900,
                "metric_key": metric,
                "value": value,
                "kind": "reported",
                "status": "admitted",
                "dims_json": "{}",
                "period_end": "2026-09-30",
                "period_type": "9M",
                "currency": "USD",
                **more,
            }
        ],
    )
    store.commit()
    (stored,) = [
        f
        for f in dcf_assume.facts.get(store, ticker, [metric]).facts
        if f.value == value and f.period_end == more.get("period_end", "2026-09-30")
    ]
    return stored.cite


@pytest.mark.parametrize(
    ("eps", "quarter", "currency", "basis"),
    [
        (1.4, "2026-12-31", "USD", "reconciles_to_GAAP"),
        (1.5, "2026-12-31", "USD", "reconciles_to_GAAP"),  # exactly five percent
        (1.51, "2026-12-31", "USD", "non_GAAP_divergent"),
        (None, "2026-12-31", "USD", "reconciles_to_GAAP"),  # net income / YTD diluted shares
        (1.4, "2027-03-31", "USD", None),
        (1.4, "2026-12-31", "CHF", None),
    ],
)
def test_consensus_eps_basis_matches_aligned_q4_and_fy(
    tmp_path: Path,
    eps: float | None,
    quarter: str,
    currency: str,
    basis: str | None,
) -> None:
    store = _store(tmp_path, "NOW")
    if eps is None:
        ytd = _add_fact(store, "NOW", "fin:net_income", 140_000_000, unit="USD")
        shares = _add_fact(
            store, "NOW", "fin:weighted_avg_shares_diluted", 100_000_000, unit="shares"
        )
    else:
        ytd, shares = _add_fact(store, "NOW", "fin:eps_diluted", eps, unit="per_share"), ""
    q4 = _add_series(
        store, f"consensus:NOW:eps_q:{quarter}", "consensus", 0.6, end=quarter, currency=currency
    )
    answer = _answer("NOW", _cite(store, "NOW"))
    answer["consensus_comparison"] = "The subject's non-GAAP consensus reflects an SBC basis gap."
    proposal, asked = _propose(store, "NOW", answer)
    assert proposal["record_issues"] == []  # the basis is a fact for the writer, not a gate
    if basis is None:
        assert "CONSENSUS EPS BASIS" not in asked
    else:
        line = next(line for line in asked.splitlines() if line.startswith("CONSENSUS EPS BASIS"))
        assert basis in line and ytd in line and shares in line and q4 in line
        assert f"implied FY GAAP EPS {(eps if eps is not None else 1.4) + 0.6:.15g}" in line
        assert "FY consensus EPS 2 [s:" in line


_PAST_YEAR_END = "2027-01-01"  # FY2026 is over and not printed yet


def test_consensus_eps_basis_holds_between_the_year_end_and_its_print(tmp_path: Path) -> None:
    store = _store(tmp_path, "NOW")
    ytd = _add_fact(store, "NOW", "fin:eps_diluted", 1.4, unit="per_share")
    q4 = _add_series(store, "consensus:NOW:eps_q:2026-12-31", "consensus", 0.6, end="2026-12-31")
    text = dcf_assume.context(store, "NOW", DOLLARS, on=_PAST_YEAR_END, engine=ENGINE)
    line = next(x for x in text.splitlines() if x.startswith("CONSENSUS EPS BASIS"))
    assert "reconciles_to_GAAP (FY ending 2026-12-31)" in line
    assert ytd in line and q4 in line and "implied FY GAAP EPS 2;" in line


_QUARTERS = (("Q1", "2026-03-31"), ("Q2", "2026-06-30"), ("Q3", "2026-09-30"))


def _add_quarters(
    store: KernelStore, metric: str, values: tuple[float, ...], **more: Any
) -> list[str]:
    return [
        _add_fact(store, "NOW", metric, v, period_type=kind, period_end=end, **more)
        for v, (kind, end) in zip(values, _QUARTERS, strict=False)
    ]


def _year(store: KernelStore, q4: float, year: float) -> None:
    for measure, value in (("eps_q", q4), ("eps", year)):
        key = f"consensus:NOW:{measure}:2026-12-31"
        _add_series(store, key, "consensus", value, end="2026-12-31")


def test_consensus_eps_basis_adds_three_quarters_over_the_model_share_count(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path, "NOW")
    _year(store, 2.39, 12.80)
    inputs = DOLLARS | {"first_year_diluted_m": 10_943.0}
    basis = dcf_assume._consensus_basis  # pyright: ignore[reportPrivateUsage]
    year_end = dt.date(2026, 12, 31)

    cites = _add_quarters(store, "fin:net_income", (30.3e9, 62.6e9), unit="USD")
    assert basis(store, "NOW", inputs, year_end, _PAST_YEAR_END) == ""  # two are not nine months
    cites.append(_add_fact(store, "NOW", "fin:net_income", 20.7e9, unit="USD", period_type="Q3"))
    line = basis(store, "NOW", inputs, year_end, _PAST_YEAR_END)
    assert "reconciles_to_GAAP" in line
    assert f"{' + '.join(cites)} / model diluted shares 10,943m" in line
    implied = float(line.partition("implied FY GAAP EPS ")[2].partition(";")[0])
    assert implied == pytest.approx(113_600 / 10_943 + 2.39) and round(implied, 2) == 12.77

    # reported share counts come before the model's own
    shares = _add_quarters(
        store, "fin:weighted_avg_shares_diluted", (10.9e9, 11.0e9, 11.1e9), unit="shares"
    )
    line = basis(store, "NOW", inputs, year_end, _PAST_YEAR_END)
    assert f"average diluted shares {' '.join(shares)}" in line and "model diluted" not in line


@pytest.mark.parametrize(
    ("more", "split", "shown"),
    [
        ({}, False, True),
        ({"currency": "CHF"}, False, False),
        ({"basis": "non_gaap"}, False, False),
        ({"dims_json": '{"segment": "Core"}'}, False, False),
        ({}, True, False),  # earnings per share before and after a split do not add
    ],
)
def test_only_like_gaap_quarters_are_added(
    tmp_path: Path, more: dict[str, Any], split: bool, shown: bool
) -> None:
    store = _store(tmp_path, "NOW")
    _year(store, 0.6, 2.0)
    _add_quarters(store, "fin:eps_diluted", (0.4, 0.5), unit="per_share")
    store.ensure_metrics([{"key": "fin:eps_diluted", "label": "EPS", "family": "financial"}])
    last = {"document_id": 900, "metric_key": "fin:eps_diluted", "value": 0.51, "unit": "per_share"}
    last |= {"issuer_id": store.issuer_id("NOW"), "kind": "reported", "status": "admitted"}
    last |= {"period_end": "2026-09-30", "period_type": "Q3", "currency": "USD", "dims_json": "{}"}
    store.insert_rows("facts", [last | more])
    if split:
        bar = {"series_key": "price:NOW", "ticker": "NOW", "kind": "price", "value": 30.0}
        bar |= {"observed_on": "2026-08-03", "captured_at": "2026-08-03T01:00:00Z"}
        bar |= {"currency": "USD", "publisher": "test", "detail_json": '{"split": 5}'}
        store.add_series([bar])
    store.commit()
    line = dcf_assume._consensus_basis(  # pyright: ignore[reportPrivateUsage]
        store, "NOW", DOLLARS, dt.date(2026, 12, 31), kit.ON
    )
    assert ("9M GAAP EPS 1.41 (" in line) is shown and bool(line) is shown


def _guide(
    store: KernelStore,
    low: float,
    high: float | None,
    quote: str,
    *,
    currency: str = "USD",
    made: str = "2026-11-01",
) -> tuple[str, str]:
    """A capex claim for the year and the passage it is from, as ``([f:ID], [p:ID])``."""
    passage = store.insert_one(
        "passages",
        {"document_id": 900, "kind": "turn", "locator_json": "{}", "text": quote},
    )
    cite = _add_fact(
        store,
        "NOW",
        "claim:capital_expenditure",
        low,
        unit=currency,
        currency=currency,
        kind="management_claim",
        period_end="2026-12-31",
        period_type=None,
        dims_json=json.dumps({"made": made, "span": "year"}),
        text_value=json.dumps(
            {
                "low": low,
                "high": high,
                "comparator": "eq" if high is None else "range",
                "span": "year",
            }
        ),
        excerpt=quote,
        passage_id=passage,
    )
    return cite, f"[p:{passage}]"


@pytest.mark.parametrize(
    ("currency", "low", "high", "quoted", "single", "stored"),
    [
        ("USD", 130e9, 145e9, "$130\u2013145B", "$130 billion", True),
        ("USD", 130e9, 145e9, "$130\u2013145B", "$145 billion", True),
        ("CHF", 3.47e9, 3.56e9, "CHF 3.47-3.56B", "CHF 3.47B", False),
        ("DKK", 60e9, 70e9, "between DKK 60 billion and DKK 70 billion", "DKK 60B", False),
    ],
)
def test_a_cited_guidance_range_keeps_both_ends_from_propose_to_save(
    tmp_path: Path,
    currency: str,
    low: float,
    high: float,
    quoted: str,
    single: str,
    stored: bool,
) -> None:
    store = _store(tmp_path, "NOW")
    cite, passage = _guide(
        store, low, high if stored else None, f"We expect capex at {quoted}.", currency=currency
    )
    source = cite if stored else f"{cite} {passage}"
    answer = _answer("NOW", _cite(store, "NOW"), base__exit_multiple=14)
    answer["narrative"] = f"Capex guidance is {single} {cite}."
    got, asked = _propose(store, "NOW", answer)
    assert f"{low:,.0f} to {high:,.0f} {currency} {source}" in asked
    assert quoted in asked and f"eq {low:,.0f}" not in asked
    (failure,) = got["withheld"]["narrative"]
    assert failure["reason"] == "guidance_range_truncated" and source in failure["detail"]

    # the whole range and the code's own token both pass, and save reads them the same way
    for text in (
        f"Capex guidance is {quoted} {source}.",
        f"Capex is {cite.replace('[', '{')[:-1]}}}.",
    ):
        answer["narrative"] = text
        passed, _ = _propose(store, "NOW", answer)
        assert passed["record_issues"] == [] and passed["withheld"] == {}
    told = passed["prose"]["narrative"]
    assert source in told and " to " in told and "{f:" not in told
    cut = {**passed, "prose": {**passed["prose"], "narrative": f"Capex is {single} {cite}."}}
    with pytest.raises(dcf.DcfError, match="no longer passes the gate"):
        dcf_assume.save(store, "NOW", cut, on=kit.ON)
    row = dcf_assume.save(store, "NOW", passed, on=kit.ON)
    assert json.loads(row["detail_json"])["source"]["assumption_pass"]["prose"]["narrative"] == told


def test_superseded_guidance_does_not_block_the_range_that_replaced_it(tmp_path: Path) -> None:
    store = _store(tmp_path, "NOW")
    old, _ = _guide(store, 130e9, 145e9, "We expect capex of $130-145B.", made="2026-08-01")
    new, _ = _guide(store, 135e9, 145e9, "We now expect capex of $135-145B.")
    answer = _answer("NOW", _cite(store, "NOW"), base__exit_multiple=14)
    answer["narrative"] = f"Capex guidance is $135-145B {new}. Management raised the low end."
    got, asked = _propose(store, "NOW", answer)
    assert new in asked and old not in asked
    assert got["record_issues"] == []
    assert dcf_assume.save(store, "NOW", got, on=kit.ON)["id"]


@pytest.mark.parametrize(
    "text",
    [
        "Capex of $130 million was low. Next year we plan $145 million.",  # two sentences
        "We spent $130 million and $145 million in two regions.",  # "and" without "between"
        "We plan $130 million to $145 billion.",  # the ends do not share a unit
        "We plan USD 130 to CHF 145 million.",
        "We plan 130 to 145 sites.",
    ],
)
def test_figures_that_are_not_one_range_are_not_read_as_guidance(tmp_path: Path, text: str) -> None:
    store = _store(tmp_path, "NOW")
    cite, _ = _guide(store, 130e6, None, text)
    answer = _answer("NOW", _cite(store, "NOW"))
    answer["narrative"] = f"Capex guidance is $130 million {cite}."
    got, asked = _propose(store, "NOW", answer)
    assert "130,000,000 to" not in asked and got["record_issues"] == []


_EXPLAINED = {
    "implied_g": "Exit multiple reflects mature software cash conversion.",
    "fade_check": "Recurring durability.",
    "cross_check_gap": "Near-term expansion outpaces fade.",
    "bear_implied_g_above_base": "Bear margin compression lowers the last cash flow.",
    "implied_q4": "Seasonality.",
    "wc_sanity": "Working capital ratios reflect the latest quarter.",
    "negative_cash_floor": "Revolving credit covers peak capex.",
    "class_check": "Growth class reflects durable expansion.",
}


def _review(store: KernelStore, *replies: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    left, prompts = list(replies), list[str]()

    def fake(prompt: str) -> llm.Completion:
        prompts.append(prompt)
        return llm.Completion(text=json.dumps(left.pop(0)), model="test")

    got = dcf_assume.propose(store, "NOW", on=kit.ON, complete=fake, review=True)
    assert left == []
    return got, prompts


def test_the_repair_restores_a_cut_guidance_range(tmp_path: Path) -> None:
    store = _store(tmp_path, "NOW")
    cite, _ = _guide(store, 130e9, 145e9, "We expect capex of $130-145B.")
    first = _answer("NOW", _cite(store, "NOW"), base__exit_multiple=14)
    second = {
        **first,
        "narrative": f"Capex guidance is $130 billion {cite}.",
        "review_reasons": _EXPLAINED | {"implied_g": f"Capex of $130 billion {cite} fades."},
    }
    whole = f"Capex guidance is $130 billion to $145 billion {cite}."
    fixed = {"prose": {"narrative": whole}, "review_reasons": {"implied_g": whole}}
    got, prompts = _review(store, first, second, second, fixed)
    repair = next(p for p in prompts if "<repair_input>" in p)
    assert (
        "guidance_range_truncated" in repair
        and "state both ends: $130.0 billion to $145.0" in repair
    )
    assert got["record_issues"] == [] and got["prose"]["narrative"] == whole


def test_reconcile_does_not_adopt_text_that_cuts_a_guidance_range(tmp_path: Path) -> None:
    store = _store(tmp_path, "NOW")
    cite, _ = _guide(store, 130e9, 145e9, "We expect capex of $130-145B.")
    revenue = _cite(store, "NOW")
    first = _answer("NOW", revenue, bear__expansion=[0.22, 0.10, 0.20, 0.08])
    second = _answer("NOW", revenue, bear__expansion=[0.22, 0.18, 0.14, 0.08])
    second |= {"revision_reason": "Smoothed the bear expansion path.", "review_reasons": {}}
    cut = {"narrative": f"Capex guidance is $130 billion {cite}.", "review_reasons": _EXPLAINED}
    got, prompts = _review(store, first, second, second, cut)
    assert "<facts_summary>" in next(p for p in prompts if "<facts_summary>" in p)
    assert got["audit"]["passes"]["pass2_reconcile"]["status"] == "rejected"
    assert got["prose"]["narrative"] == second["narrative"] and got["withheld"] == {}
    good = {"narrative": f"Capex guidance is $130-145B {cite}.", "review_reasons": _EXPLAINED}
    again, _ = _review(store, first, second, second, good)
    assert again["audit"]["passes"]["pass2_reconcile"]["status"] == "applied"
    assert again["record_issues"] == []


def test_context_and_review_diagnostics_expose_strategic_investments_and_ytd_cfo(
    tmp_path: Path,
) -> None:
    store = kit.store_for(tmp_path, "NOW")
    kit.evidence(store, "NOW")
    inputs = DOLLARS | {"strategic_investments_m": 123.125, "ytd:operating_cash_flow_m": 310}
    kit.saved(store, "NOW", ENGINE, inputs)
    got, asked = _propose(store, "NOW", _answer("NOW", _cite(store, "NOW")))
    assert "strategic_investments_m: 123.125m" in asked
    assert f"${123.125 / inputs['diluted_shares_m']:.15g} per traded share" in asked
    assert "% of base model equity value" in asked
    cfo = next(line for line in asked.splitlines() if line.startswith("YTD CFO GAP"))
    assert "model 310m vs summed reported quarterly CFO 252m" in cfo
    assert cfo.count("[f:") == 3
    # Shift-Left Wave 2 auto-refreshes stale ytd:operating_cash_flow_m from 310 -> 252
    assert float(got["synced_changes"]["ytd:operating_cash_flow_m"]) == pytest.approx(252.0)
    assert not any(
        line.startswith("YTD CFO GAP") for line in got["diagnostics"]["balance_evidence"]
    )
    for value, show in ((289.8, False), (289.81, True)):
        text = dcf_assume.context(
            store,
            "NOW",
            inputs | {"ytd": {"operating_cash_flow_m": value}},
            on=kit.ON,
            engine=ENGINE,
            equity_m=1000.0,
        )
        assert ("YTD CFO GAP" in text) is show
        assert "12.31250000% of base model equity value" in text
    # a share of equity value would tell the blind pass the value it must not see
    _, prompts = _review(
        store,
        answer := _answer("NOW", _cite(store, "NOW")),
        answer | {"review_reasons": _EXPLAINED},
        answer | {"review_reasons": _EXPLAINED},
    )
    assert "strategic_investments_m: 123.125m\n" in prompts[0]
    assert "of base model equity value" not in prompts[0] and "per traded share" not in prompts[0]
    assert "of base model equity value" in prompts[1].partition("Reference Pass 1 context")[0]


def test_pass_2_resolves_or_discloses_what_the_checks_would_flag(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "NOW")
    kit.evidence(store, "NOW")
    inputs = DOLLARS | {"strategic_investments_m": 2434.0, "bear:exit_multiple": 40.0}
    base = kit.saved(store, "NOW", ENGINE, inputs)
    flat = {"bear__exit_multiple": 40.0}
    first = _answer("NOW", _cite(store, "NOW"), **flat, base__expansion=[0.21, 0.19, 0.15, 0.11])
    told = f"The value includes strategic investments of $2,434 million [s:{base['id']}]."
    second = first | {"reasoning": told, "review_reasons": _EXPLAINED}
    got, prompts = _review(store, first, second, second)
    asked = prompts[1].partition("<pass1_proposal>")[0]
    assert "W8: Strategic investments add 2,434m USD" in asked
    assert "[BLOCK] T6: Bear implied perpetual growth" in asked
    assert "W6:" not in asked  # deduplicated against T6 in preview_flags
    assert f"the prior run that holds it, [s:{base['id']}]" in asked
    assert "W8:" not in prompts[0] and "T6:" not in prompts[0]  # Pass 1 stays blind
    assert got["record_issues"] == []
    row = dcf_assume.save(store, "NOW", got, on=kit.ON)
    flags = {f.id for f in dcf_check.check_run(store, row).flags}
    assert "W8" not in flags and "W6" in flags

    # a draft that already discloses the amount is not asked to do so again
    _, prompts = _review(
        store,
        second,
        second | {"narrative": "Renewals carry the case."},
        second | {"narrative": "Renewals carry the case."},
    )
    assert "W8:" not in prompts[1].partition("<pass1_proposal>")[0]


def test_peers_not_discussed_are_an_advisory_and_never_block_a_save(tmp_path: Path) -> None:
    store = _store(tmp_path, "VEEV")
    _add_series(store, "valuation:ORCL:forward_pe", "valuation", 34.125, end="2028-05-31")
    _add_series(store, "valuation:PTC:forward_pe", "valuation", 21.25, end="2027-09-30")
    answer = _answer("VEEV", _cite(store, "VEEV"), base__exit_multiple=14)
    answer["consensus_comparison"] += " ORCL is named here, not in the peer discussion."
    got, asked = _propose(store, "VEEV", answer)
    assert "ORCL: 34.125x (FY ending 2028-05-31)" in asked
    assert "PTC: 21.25x (FY ending 2027-09-30)" in asked and "CERT: no multiple on file" in asked
    (note,) = got["advisories"]
    for peer in ("PTC (21.25x, FY ending 2027-09-30)", "ORCL (34.125x, FY ending 2028-05-31)"):
        assert peer in note
    assert "CRM (18x" in note and "CERT" not in note  # CERT has no multiple to compare
    assert got["record_issues"] == []
    page = reader.assume_page(store, "VEEV", got)
    assert (
        "does not stop a save" in page and "ORCL (34.125x" in page and "Save as a new run" in page
    )

    # a company's name counts as its ticker does, and a bad rationale is left out on its own
    answer["reasoning"] = "Salesforce, SAP and Workday test the multiple, and Oracle is adjacent."
    next(r for r in answer["assumption_records"] if r["field"] == "exit_multiple_y5")["anchor"] = (
        "PTC offers a regulated-industry comparison."
    )
    answer["excluded_peers"] = {"MNDY": "Too small to compare.", "NOW": "It trades at 99x."}
    passed, _ = _propose(store, "VEEV", answer)
    assert passed["excluded_peers"] == {"MNDY": "Too small to compare."}
    notes = " | ".join(passed["advisories"])
    assert "excluded_peers.NOW was left out" in notes and "CRM" not in notes and "ORCL" not in notes
    assert passed["record_issues"] == []
    row = dcf_assume.save(store, "VEEV", passed, on=kit.ON)
    kept = json.loads(row["detail_json"])["source"]["assumption_pass"]
    assert kept["excluded_peers"] == passed["excluded_peers"]


@pytest.mark.parametrize("basis", ["gaap", "ex_sbc", "driver"])
def test_plain_sentences_about_basis_rank_and_direction_pass(tmp_path: Path, basis: str) -> None:
    """Each was refused once by a pattern that read words and not facts."""
    if basis == "driver":
        ticker, store = "NOW", _store(tmp_path, "NOW")
        answer = _answer("NOW", _cite(store, "NOW"), base__exit_multiple=14)
    else:
        ticker, store = "ACME", kit.store_for(tmp_path, "ACME")
        kit.evidence(store, ticker)
        sbc = {"near_sbc_pct": 130 / 950, "near_op_margin": 0.05 if basis == "gaap" else 0.20}
        kit.saved(store, ticker, "fcff", FCFF | {"margin_basis": basis} | sbc)
        answer = assumption_answer(_cite(store, ticker))
        for rec in answer["assumption_records"]:
            rec["anchor_class"], rec["anchor"] = "calculation", "Scale carries the margin."
    _add_series(store, f"price:{ticker}", "price", 10_000)
    margin = _add_fact(
        store,
        ticker,
        "kpi:gaap_operating_margin",
        12.0,
        unit="pct",
        currency=None,
        period_end="2025-12-31",
        period_type="FY",
    )
    answer["narrative"] = (
        "Downside from churn is limited. The second-largest driver is gross margin. "
        f"FY2025 GAAP operating margin was 12% {margin}. There is upside to growth if seats recover."
    )
    answer["reasoning"] = (
        "The largest judgment is expansion, and the bear case has lower growth than the base. "
        "The ex-SBC operating margin is a proposal lever, and GAAP operating margin is lower."
    )
    answer["consensus_comparison"] = "Peer multiples use non-GAAP consensus."
    got, _ = _propose(store, ticker, answer)
    assert got["record_issues"] == [] and got["withheld"] == {}
    row = dcf_assume.save(store, ticker, got, on=kit.ON)
    told = json.loads(row["detail_json"])["source"]["assumption_pass"]["prose"]
    assert told["narrative"] == answer["narrative"]


def test_factual_summary_matches_the_saved_run_and_the_owner_sees_it(tmp_path: Path) -> None:
    store = _store(tmp_path, "NOW")
    prior = dcf.latest(store, "NOW")
    assert prior is not None
    _add_series(store, "price:NOW", "price", 35.237)
    answer = _answer("NOW", _cite(store, "NOW"), base__expansion=[0.21, 0.19, 0.15, 0.11])
    # No LLM-supplied summary may influence the evaluated facts.
    answer["assumption_pass"] = {"facts_summary": {"headline": {"base": 100_000}}}
    got, _ = _propose(store, "NOW", answer)
    summary = got["assumption_pass"]["facts_summary"]
    assert got["record_issues"] == []
    proposed = reader.assume_page(store, "NOW", got)
    row = dcf_assume.save(store, "NOW", got, on=kit.ON)
    run = json.loads(row["detail_json"])
    saved = run["source"]["assumption_pass"]["facts_summary"]
    expected = run["scenarios"]["expected"]
    assert saved == json.loads(json.dumps(summary))
    assert saved["headline"] == {
        **got["preview"],
        "expected": expected,
        "price": 35.237,
        "base_upside_pct": (got["preview"]["base"] - 35.237) / 35.237,
        "expected_upside_pct": (expected - 35.237) / 35.237,
    }
    assert saved["prior_bridge"] == {
        "run_id": prior["id"],
        "base_value": prior["value"],
        "delta_per_share": row["value"] - prior["value"],
        "delta_pct": (row["value"] - prior["value"]) / prior["value"],
    }
    assert saved["ranked_sensitivities"] == [
        [j["rank"], j["label"], j["effect_per_share"]]
        for j in got["diagnostics"]["largest_judgments_per_share"]
    ]
    panel = reader.dcf_panel(store, "NOW")
    for case in dcf_drivers.CASES:
        alt = run["outputs"]["cross_check_value"][case]
        headline = got["preview"][case]
        assert saved["cross_check"][case] == {
            "method": "perpetuity",
            "value_per_share": alt,
            "gap_pct": (alt - headline) / abs(headline),
        }
        case_inputs = run["inputs"] | {
            k.replace(f"{case}:", "base:", 1): v
            for k, v in run["inputs"].items()
            if k.startswith(f"{case}:")
        }
        low = min(dcf_drivers.acv(case_inputs)["rows"], key=lambda r: r["cash"])
        floor = {"year": low["year"], "cash_m": low["cash"], "basis": "levered"}
        assert saved["cash_floors"][case] == floor
        for page in (proposed, panel):
            assert f"${headline:,.2f}</td>" in page and f"${alt:,.2f} (perpetuity)" in page
            assert f"m in {low['year']} (levered)" in page
    assert len({c["cash_m"] for c in saved["cash_floors"].values()}) == 3
    for page in (proposed, panel):
        assert "Computed by the model" in page and "Live price $35.24: base " in page
        assert f"Prior run {prior['id']}: base ${prior['value']:,.2f}, changed by " in page
        assert saved["ranked_sensitivities"][0][1] in page
    page = reader.company(store, "NOW", tmp_path)  # /c/NOW
    assert "class='dcf-facts'" in page and "Lowest year-end cash" in page
    # the facts are those of the run that holds them: an owner's edit makes another run
    dcf.edit(store, "NOW", {"base:expansion:y1": "0.17"}, on=kit.ON, reason="Test")
    assert "Computed by the model" not in reader.dcf_panel(store, "NOW")


def test_a_year_that_only_the_base_case_sets_stays_out_of_the_other_cases() -> None:
    plain = dcf_assume.build_factual_summary(dcf.run(ENGINE, DOLLARS))
    spent = DOLLARS | {"base:sales_marketing:y3": 2.0}  # one year of losses in the base alone
    summary = dcf_assume.build_factual_summary(dcf.run(ENGINE, spent))
    assert summary["cash_floors"]["base"]["cash_m"] < plain["cash_floors"]["base"]["cash_m"]
    for case in ("bear", "bull"):
        assert summary["cash_floors"][case] == plain["cash_floors"][case]
        assert summary["cross_check"][case] == plain["cross_check"][case]


@pytest.mark.parametrize(
    ("headline", "other", "method"),
    [
        ("Exit multiple", "Perpetuity", "perpetuity"),
        ("Perpetuity", "Exit multiple", "exit_multiple"),
    ],
)
def test_an_fcff_cross_check_is_the_other_terminal_method(
    headline: str, other: str, method: str
) -> None:
    run = dcf.run("fcff", FCFF | {"ytd:fcf_m": 150, "terminal_method": headline})
    summary = dcf_assume.build_factual_summary(run)
    for case, moved in (("bear", dcf.BEAR_SEED), ("base", {}), ("bull", dcf.BULL_SEED)):
        inputs = dcf.shift("fcff", run["inputs"], case, moved)
        alt = dcf.fcff(inputs | {"terminal_method": other})["value_per_share"]
        check = summary["cross_check"][case]
        assert (check["method"], check["value_per_share"]) == (method, alt)
        assert check["gap_pct"] != 0
        cash = 2000 - 150 + dcf.fcff(inputs)["rows"][0]["fcf"]
        assert summary["cash_floors"][case] == {"year": 1, "cash_m": cash, "basis": "unlevered"}
    assert "prior_bridge" not in summary


def test_an_fcff_case_that_cannot_be_valued_has_no_cross_check_or_cash_floor() -> None:
    run = dcf.run("fcff", FCFF | {"exit_multiple": 1.0})
    assert run["scenarios"]["bear"]["value_per_share"] is None
    summary = dcf_assume.build_factual_summary(run)
    assert summary["headline"]["bear"] is None and summary["headline"]["expected"] is None
    assert summary["cross_check"]["bear"] is None and summary["cash_floors"]["bear"] is None
    for case in ("base", "bull"):
        assert summary["cross_check"][case] and summary["cash_floors"][case]


def test_a_mature_driver_is_checked_against_its_exit_multiple() -> None:
    run = dcf.run(ENGINE, DOLLARS | {"company_class": "mature"})
    summary = dcf_assume.build_factual_summary(run)
    for case in dcf_drivers.CASES:
        check = summary["cross_check"][case]
        assert check["method"] == "exit_multiple" and abs(check["gap_pct"]) > 1e-6
        assert check["value_per_share"] == run["outputs"]["cross_check_value"][case]


def test_a_platform_run_has_values_and_no_cash_schedule() -> None:
    summary = dcf_assume.build_factual_summary(dcf.run("platform_fcfe", PLATFORM))
    assert all(summary["headline"][case] for case in dcf_drivers.CASES)
    none = dict.fromkeys(dcf_drivers.CASES)
    assert summary["cash_floors"] == none and summary["cross_check"] == none


@pytest.mark.parametrize(("currency", "price"), [("USD", 35.0), ("EUR", None)])
def test_a_quote_in_another_currency_gives_no_upside(
    tmp_path: Path, currency: str, price: float | None
) -> None:
    store = _store(tmp_path, "NOW")
    _add_series(store, "price:NOW", "price", 35.0, currency=currency)
    got, _ = _propose(store, "NOW", _answer("NOW", _cite(store, "NOW"), base__exit_multiple=14))
    headline = got["assumption_pass"]["facts_summary"]["headline"]
    assert headline["price"] == price and headline["base"] > 0
    assert (headline["base_upside_pct"] is None) == (headline["expected_upside_pct"] is None)
    assert (headline["base_upside_pct"] is None) == (price is None)
    page = reader.assume_page(store, "NOW", got)
    assert ("No live price in the model&#x27;s currency" in page) == (price is None)
    row = dcf_assume.save(store, "NOW", got, on=kit.ON)
    saved = json.loads(row["detail_json"])["source"]["assumption_pass"]["facts_summary"]
    assert saved["headline"] == headline


@pytest.mark.parametrize(
    ("fx", "quoted", "shown"),
    [
        (0.15, "USD", True),  # the value per ADR is in dollars, as the quote is
        (1.0, "USD", False),  # no conversion: the value is still in kroner
        (1.0, "DKK", True),
        (0.15, "DKK", False),
    ],
)
def test_upside_compares_the_quote_with_the_currency_of_the_value_per_share(
    tmp_path: Path, fx: float, quoted: str, shown: bool
) -> None:
    """NVO reports in DKK, and its ADR trades in USD."""
    store = kit.store_for(tmp_path, "NVO")
    kit.evidence(store, "NVO")
    kit.saved(store, "NVO", "fcff", FCFF | {"adr_ratio": 1.0, "fx_to_usd": fx})
    _add_series(store, "price:NVO", "price", 50.0, currency=quoted)
    cite = _cite(store, "NVO")
    answer = assumption_answer(cite, narrative=f"Revenue was $950 million {cite}. Growth fades.")
    got, _ = _propose(store, "NVO", answer)
    headline = got["assumption_pass"]["facts_summary"]["headline"]
    assert headline["base"] == got["preview"]["base"] > 0
    if shown:
        assert headline["price"] == 50.0
        assert headline["base_upside_pct"] == pytest.approx(headline["base"] / 50.0 - 1)
        assert headline["expected_upside_pct"] == pytest.approx(headline["expected"] / 50.0 - 1)
    else:
        assert headline["price"] is None
        assert headline["base_upside_pct"] is None and headline["expected_upside_pct"] is None


def test_context_includes_margin_guidance_and_blind_safe_readout_context(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "NOW")
    kit.evidence(store, "NOW")
    issuer_id = store.ensure_issuer("NOW")
    _add_fact(
        store,
        "NOW",
        "claim:calc:operating_margin",
        31.5,
        unit="percent",
        basis="non_gaap",
        kind="management_claim",
        period_end="2026-12-31",
        period_type=None,
        dims_json=json.dumps({"made": "2026-09-30", "span": "quarter", "basis": "non_gaap"}),
        text_value=json.dumps(
            {
                "low": 31.5,
                "high": None,
                "comparator": "eq",
                "span": "quarter",
            }
        ),
        excerpt="Q4 non-GAAP operating margin of 31.5%",
    )
    store.insert_one(
        "artifacts",
        {
            "issuer_id": issuer_id,
            "kind": "post_earnings_readout",
            "period_end": "2026-09-30",
            "body_md": (
                "## What changed\n\nEnterprise AI seat expansion accelerated in Q3.\n\n"
                "Unapproved FV $999 [s:123].\n\n## Valuation\n\nSpot price $800 [s:124]."
            ),
            "citations_json": "[]",
            "input_sha256": "sha-test-ro",
            "policy_version": "p1",
            "model": "gemini-4-neon-high",
            "prompt_version": "v1",
            "verification": "gate-v22",
            "created_at": "2026-10-29T00:00:00+00:00",
        },
    )
    store.commit()
    ctx = dcf_assume.context(store, "NOW", dict(FCFF), on=kit.ON, hide_price=True)
    assert "calc:operating_margin" in ctx and "31.5" in ctx
    assert "Enterprise AI seat expansion accelerated" in ctx
    assert "$999" not in ctx and "$800" not in ctx and "[s:123]" not in ctx


def _fcff_store(tmp_path: Path, **more: Any) -> tuple[KernelStore, dict[str, Any]]:
    """A saved FCFF run and an answer that gives each horizon its own multiple."""
    store = kit.store_for(tmp_path, "ACME")
    kit.evidence(store, "ACME")
    kit.saved(store, "ACME", "fcff", FCFF | more)
    cite = _cite(store, "ACME")
    answer = assumption_answer(cite, narrative=f"Revenue was $950 million {cite}. Growth fades.")
    for rec in answer["assumption_records"]:
        rec["anchor_class"], rec["anchor"] = "judgment", "The company does not disclose it."
        rec["confidence"] = "low"
        if rec["field"] == "exit_multiple_y5":
            rec["observable"] = "Revenue growth in the middle of the forecast."
    return store, answer


def test_an_fcff_proposal_keeps_a_year5_multiple_with_its_own_record(tmp_path: Path) -> None:
    store, answer = _fcff_store(tmp_path)
    got, asked = _propose(store, "ACME", answer)
    task = asked.partition("</evidence>")[2]
    assert '"exit_multiple_y5": 18.0' in task and '"exit_multiple": 15.0' in task
    assert "Year-5 revenue and EBITDA growth" in task and "lifecycle stage" in task
    assert (got["changes"]["exit_multiple_y5"], got["changes"]["exit_multiple"]) == ("18.0", "16.0")
    assert (got["record_issues"], got["refused"], got["withheld"]) == ([], {}, {})
    assert not any("Year 5" in note for note in got.get("advisories", []))
    row = dcf_assume.save(store, "ACME", got, on=kit.ON)
    detail = json.loads(row["detail_json"])
    assert (
        detail["inputs"]["exit_multiple_y5"] == 18.0 and detail["inputs"]["exit_multiple"] == 16.0
    )
    why = detail["source"]["assumption_pass"]["why"]
    assert why["exit_multiple_y5"]["observable"] != why["exit_multiple"]["observable"]
    exits = detail["outputs"]["exit"]
    assert [exits[c]["5"]["exit_multiple"] for c in dcf_drivers.CASES] == [16.0, 18.0, 20.0]
    assert exits["bear"]["5"]["irr"] < exits["base"]["5"]["irr"] < exits["bull"]["5"]["irr"]


@pytest.mark.parametrize("value", [0.4, 75.1, "18x", "absent"])
def test_a_year5_multiple_out_of_bounds_or_absent_is_refused(tmp_path: Path, value: Any) -> None:
    store, answer = _fcff_store(tmp_path)
    answer["exit_multiple_y5"] = value
    if value == "absent":
        del answer["exit_multiple_y5"]
    got, _ = _propose(store, "ACME", answer)
    assert "exit_multiple_y5" not in got["changes"] and "exit_multiple_y5" in got["refused"]


def test_the_year5_record_is_required_only_where_the_model_reads_the_multiple(
    tmp_path: Path,
) -> None:
    store, answer = _fcff_store(tmp_path)
    full, _ = _propose(store, "ACME", answer)
    records = answer["assumption_records"]
    answer["assumption_records"] = [r for r in records if r["field"] != "exit_multiple_y5"]
    got, _ = _propose(store, "ACME", answer)
    assert got["record_issues"] == ["missing record for exit_multiple_y5"]
    full["why"].pop("exit_multiple_y5")
    with pytest.raises(dcf.DcfError, match="missing required records: exit_multiple_y5"):
        dcf_assume.save(store, "ACME", full, on=kit.ON)

    growth = {**records[-1], "field": "terminal_growth_g"}
    answer["assumption_records"] = [
        r for r in records if not r["field"].startswith("exit_multiple")
    ] + [growth]
    answer |= {"terminal_method": "Perpetuity", "exit_multiple": None, "exit_multiple_y5": None}
    got, _ = _propose(store, "ACME", answer)
    assert got["record_issues"] == [] and got["refused"] == {}
    assert dcf_assume.save(store, "ACME", got, on=kit.ON)["id"]


def test_a_year5_multiple_copied_from_year10_is_noted_while_growth_still_fades(
    tmp_path: Path,
) -> None:
    store, answer = _fcff_store(tmp_path)
    answer["exit_multiple_y5"] = answer["exit_multiple"]
    got, _ = _propose(store, "ACME", answer)
    (note,) = [n for n in got["advisories"] if n.startswith("Year 5 exits at")]
    assert "Year-10 multiple (16x)" in note
    assert got["record_issues"] == []  # advice, not a refusal
    for part in answer["segments"].values():  # growth has settled: one multiple is consistent
        part["near_term_growth"] = part["terminal_growth"]
    settled, _ = _propose(store, "ACME", answer)
    assert not any("Year 5" in n for n in settled.get("advisories", []))


def test_year5_exit_notes_read_the_order_of_the_cases() -> None:
    run = dcf.run("fcff", FCFF | {"exit_multiple_y5": 18.0})
    assert dcf_assume._y5_exit_notes("fcff", run) == []  # pyright: ignore[reportPrivateUsage]
    run = dcf.run("fcff", FCFF | {"exit_multiple_y5": 18.0, "bear:exit_multiple": 3.0})
    (note,) = dcf_assume._y5_exit_notes("fcff", run)  # pyright: ignore[reportPrivateUsage]
    assert note.endswith("bear to base to bull: 21x, 18x, 20x")


@pytest.mark.parametrize("draft", ["far", "copied"])
def test_pass_2_sees_the_year5_warning_of_an_fcff_draft_and_may_fix_it(
    tmp_path: Path, draft: str
) -> None:
    store, answer = _fcff_store(tmp_path)
    first = {**answer, "exit_multiple_y5": 60.0 if draft == "far" else answer["exit_multiple"]}
    second = {
        **answer,
        "revision_reason": "The middle-year multiple now fits the growth of that year.",
        "review_reasons": _EXPLAINED,
    }
    left, prompts = [first, second], list[str]()

    def fake(prompt: str) -> llm.Completion:
        prompts.append(prompt)
        # a third call reconciles the prose, which did not change
        return llm.Completion(text=json.dumps(left.pop(0) if left else second), model="test")

    got = dcf_assume.propose(store, "ACME", on=kit.ON, complete=fake, review=True)
    asked = prompts[1].partition("<pass1_proposal>")[0]
    assert ("X3: " in asked) is (draft == "far")
    assert "W7: " not in asked  # deduplicated against X3 when X3 triggers at BLOCK/ESCALATE
    assert ("Year 5 exits at the Year-10 multiple (16x)" in asked) is (draft == "copied")
    diagnostics = prompts[1].partition("<computed_diagnostics>")[2]
    assert f'"exit_multiple": {first["exit_multiple_y5"]}' in diagnostics
    assert got["audit"]["revised_levers"] == ["exit_multiple_y5"]
    assert got["changes"]["exit_multiple_y5"] == "18.0"
    assert not any("without any open consistency flag" in i for i in got["record_issues"])
