"""Tests for Option B (paid_out) Exit IRR, Year-5/10 multiples, run-native checks, and judge."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

from kernel import dcf, dcf_check, dcf_drivers, dcf_exit, dcf_judge, valuation
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests import dcf_synthetic as synthetic

ENGINE = "driver:acv"
DOLLARS = {k: v for k, v in synthetic.ACV.items() if k not in ("adr_ratio", "fx_to_usd")}


def test_xirr_solves_known_return_heavy_investment_and_rejects_multi_root() -> None:
    rate = dcf_exit.xirr([(0.0, -1000.0), (5.0, 1610.51)])
    assert rate is not None and rate == pytest.approx(0.10, abs=1e-5)
    # Heavy-investment stream with a temporary negative Year-2 flow still has one unique root
    growth_flows = [(0.0, -1000.0), (1.0, 50.0), (2.0, -100.0), (3.0, 200.0), (5.0, 2200.0)]
    growth_irr = dcf_exit.xirr(growth_flows)
    assert growth_irr is not None
    residual = sum(a / (1.0 + growth_irr) ** t for t, a in growth_flows)
    assert abs(residual) < 1e-4
    # Genuinely multi-root stream (exact roots at 10% and 20%) -> None
    assert dcf_exit.xirr([(0.0, -100.0), (1.0, 230.0), (2.0, -132.0)]) is None
    # No initial outflow -> None
    assert dcf_exit.xirr([(0.0, 100.0), (1.0, 50.0)]) is None


def test_year10_paid_out_irr_equals_wacc_when_price_equals_value_with_zero_net_cash() -> None:
    clean = {
        **DOLLARS,
        "cash_m": 0.0,
        "total_debt_m": 0.0,
        "strategic_investments_m": 0.0,
        "cost_of_debt": 0.0,
        "company_class": "growth",
    }
    first = dcf_drivers.acv(clean)
    at_value = {**clean, "price": float(first["value_per_share"])}
    got = dcf_drivers.acv(at_value)
    exit10 = got["exit"]["base"]["10"]
    assert exit10["irr"] == pytest.approx(float(got["wacc"]), abs=1e-6)
    assert exit10["cash_basis"] == "paid_out" and exit10["shares_basis"] == "constant"
    # Redundant legacy return_year_6 / return_year_10 must not appear beside outputs["exit"]
    assert "return_year_6" not in got and "return_year_10" not in got


def test_year5_exit_multiple_moves_y5_irr_without_changing_intrinsic_value() -> None:
    base = dcf_drivers.acv(DOLLARS)
    with_y5 = dcf_drivers.acv(
        {
            **DOLLARS,
            "bear:exit_multiple_y5": 14.0,
            "base:exit_multiple_y5": 18.0,
            "bull:exit_multiple_y5": 22.0,
        }
    )
    higher_y5 = dcf_drivers.acv(
        {
            **DOLLARS,
            "bear:exit_multiple_y5": 14.0,
            "base:exit_multiple_y5": 24.0,
            "bull:exit_multiple_y5": 22.0,
        }
    )
    assert with_y5["scenarios"] == base["scenarios"] == higher_y5["scenarios"]
    assert "5" not in base["exit"]["base"]
    assert higher_y5["exit"]["base"]["5"]["irr"] > with_y5["exit"]["base"]["5"]["irr"]


def test_stub_year_holding_period_and_negative_exit_reasons() -> None:
    late = {
        **DOLLARS,
        "valuation_date": dcf_drivers.ordinal("2026-12-26"),
        "fiscal_year_end": dcf_drivers.ordinal("2026-12-31"),
        "balance_date": dcf_drivers.ordinal("2026-09-30"),
    }
    got = dcf_drivers.acv(late)
    assert got["exit"]["base"]["10"]["holding_years"] == pytest.approx(9.0 + 5.0 / 365.0, abs=1e-6)
    # Huge opening debt wipes out exit equity -> irr is None with explicit reason
    wiped = dcf_drivers.acv({**late, "total_debt_m": 1_000_000.0})
    assert wiped["exit"]["base"]["10"]["irr"] is None
    assert wiped["exit"]["base"]["10"]["irr_reason"] == "non_positive_exit_equity"


def test_spec_supports_optional_exit_multiple_y5_and_keeps_old_runs_valid() -> None:
    now = dcf_drivers.load_spec("NOW")
    assert now is not None
    assert any(v.key == "exit_multiple_y5" for v in now.levers)
    raw = json.loads(
        (Path(__file__).resolve().parents[1] / "dcf_specs" / "NOW.json").read_text("utf-8")
    )
    raw_without = {
        **raw,
        "levers": [lv for lv in raw["levers"] if lv["key"] != "exit_multiple_y5"],
    }
    parsed = dcf_drivers.parse_spec(raw_without)
    assert not any(v.key == "exit_multiple_y5" for v in parsed.levers)
    # A run saved without exit_multiple_y5 still passes spec_check against a spec that lists it
    dcf_drivers.spec_check(now, ENGINE, DOLLARS)


def test_dcf_edit_can_add_exit_multiple_y5_to_an_existing_run(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "NOW")
    kit.evidence(store, "NOW")
    kit.saved(store, "NOW", ENGINE, DOLLARS)
    edited = dcf.edit(
        store,
        "NOW",
        {
            "bear:exit_multiple_y5": "14.0",
            "base:exit_multiple_y5": "18.0",
            "bull:exit_multiple_y5": "22.0",
        },
        on="2026-11-21",
        preview=False,
    )
    assert isinstance(edited, sqlite3.Row)
    detail = json.loads(edited["detail_json"])
    assert detail["inputs"]["base:exit_multiple_y5"] == 18.0
    assert "5" in detail["outputs"]["exit"]["base"]
    store.close()


def _tamper(row: sqlite3.Row, fn: Callable[[dict[str, Any]], Any]) -> sqlite3.Row:
    detail = cast(dict[str, Any], json.loads(row["detail_json"]))
    fn(detail)
    return cast(sqlite3.Row, {**dict(row), "detail_json": json.dumps(detail)})


def test_check_run_passes_clean_run_and_catches_bridge_wacc_quotes_and_brief_links(
    tmp_path: Path,
) -> None:
    store = kit.store_for(tmp_path, "NOW")
    kit.evidence(store, "NOW")
    inputs = {
        **DOLLARS,
        "bear:exit_multiple_y5": 14.0,
        "base:exit_multiple_y5": 18.0,
        "bull:exit_multiple_y5": 22.0,
    }
    row = kit.saved(store, "NOW", ENGINE, inputs)
    clean = dcf_check.check_run(store, row)
    assert clean.ok and not clean.blocks

    # M1: corrupted bridge, scenario order (from top-level detail['scenarios']), and lost override
    bad_bridge = _tamper(row, lambda d: d["outputs"].update({"pv_flows_m": 1.0}))
    assert "M1" in {f.id for f in dcf_check.check_run(store, bad_bridge).blocks}
    bad_order = _tamper(
        row,
        lambda d: d["scenarios"].update(
            {"bear": {"value_per_share": 500.0}, "base": {"value_per_share": 100.0}}
        ),
    )
    assert "M1" in {f.id for f in dcf_check.check_run(store, bad_order).blocks}

    # M2: WACC mismatch, corrupted IRR root, irr <= -1.0, or wrong purchase flow
    bad_wacc = _tamper(row, lambda d: d["outputs"].update({"wacc": 0.25}))
    assert "M2" in {f.id for f in dcf_check.check_run(store, bad_wacc).blocks}
    bad_irr = _tamper(row, lambda d: d["outputs"]["exit"]["base"]["10"].update({"irr": 0.42}))
    assert "M2" in {f.id for f in dcf_check.check_run(store, bad_irr).blocks}
    bad_neg_irr = _tamper(row, lambda d: d["outputs"]["exit"]["base"]["10"].update({"irr": -1.0}))
    assert "M2" in {f.id for f in dcf_check.check_run(store, bad_neg_irr).blocks}
    bad_buy = _tamper(
        row,
        lambda d: d["outputs"]["exit"]["base"]["10"]["flows"].__setitem__(0, [0.0, -1.0]),
    )
    assert "M2" in {f.id for f in dcf_check.check_run(store, bad_buy).blocks}

    # E2: quote verification checks exact substring and speaker against stored passage
    doc_id = store.insert_one(
        "documents",
        {"issuer_id": store.issuer_id("NOW"), "kind": "earnings_call", "source": "ir"},
    )
    pid = store.insert_one(
        "passages",
        {
            "document_id": doc_id,
            "kind": "prepared_remarks",
            "speaker": "Bill McDermott",
            "locator_json": "{}",
            "text": "Subscription growth remained durable above twenty percent.",
        },
    )
    store.commit()
    good_q = _tamper(
        row,
        lambda d: d.update(
            {
                "quotes": [
                    {
                        "cite": f"[p:{pid}]",
                        "speaker": "Bill McDermott",
                        "quote": "Subscription growth remained durable",
                    }
                ]
            }
        ),
    )
    assert "E2" not in {f.id for f in dcf_check.check_run(store, good_q).blocks}
    bad_speaker = _tamper(
        row,
        lambda d: d.update(
            {
                "quotes": [
                    {
                        "cite": f"[p:{pid}]",
                        "speaker": "Wrong Exec",
                        "quote": "Subscription growth remained durable",
                    }
                ]
            }
        ),
    )
    assert "E2" in {f.id for f in dcf_check.check_run(store, bad_speaker).blocks}
    bad_quote = _tamper(
        row,
        lambda d: d.update(
            {
                "quotes": [
                    {
                        "cite": f"[p:{pid}]",
                        "speaker": "Bill McDermott",
                        "quote": "Not in passage",
                    }
                ]
            }
        ),
    )
    assert "E2" in {f.id for f in dcf_check.check_run(store, bad_quote).blocks}

    # E2: passage belonging to another issuer is blocked
    other_id = store.insert_one(
        "issuers", {"ticker": "OTHER", "list_type": "watchlist", "name": "Other Corp"}
    )
    other_doc = store.insert_one(
        "documents", {"issuer_id": other_id, "kind": "earnings_call", "source": "ir"}
    )
    other_pid = store.insert_one(
        "passages",
        {
            "document_id": other_doc,
            "kind": "prepared_remarks",
            "speaker": "Bill McDermott",
            "locator_json": "{}",
            "text": "Subscription growth remained durable above twenty percent.",
        },
    )
    store.commit()
    foreign_q = _tamper(
        row,
        lambda d: d.update(
            {
                "quotes": [
                    {
                        "cite": f"[p:{other_pid}]",
                        "speaker": "Bill McDermott",
                        "quote": "Subscription growth remained durable",
                    }
                ]
            }
        ),
    )
    assert "E2" in {f.id for f in dcf_check.check_run(store, foreign_q).blocks}

    # Cross-artifact W2/W3 brief checks live in cohesion.py, not dcf_check
    assert not ({"W2", "W3"} & {f.id for f in dcf_check.check_run(store, row).flags})
    store.close()


def test_dcf_save_and_edit_enforce_gate_atomically(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "NOW")
    kit.evidence(store, "NOW")
    row = kit.saved(store, "NOW", ENGINE, DOLLARS)
    before_id = int(row["id"])
    # An owner edit that breaks M1 case order (bear > base) is blocked and rolled back by dcf.edit
    with pytest.raises(dcf.DcfError, match="blocked by DCF gate"):
        dcf.edit(
            store,
            "NOW",
            {"bear:exit_multiple": "50.0", "base:exit_multiple": "10.0"},
            on="2026-11-21",
            reason="Broken order",
        )
    latest = dcf.latest(store, "NOW")
    assert latest is not None and int(latest["id"]) == before_id
    store.close()


def test_grade_run_cli_unknown_author_and_peers_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from kernel import __main__ as cli
    from kernel import llm, loop

    store = kit.store_for(tmp_path, "NOW")
    kit.evidence(store, "NOW")
    kit.saved(store, "NOW", ENGINE, DOLLARS, source={})
    db = tmp_path / "k.db"
    store.close()

    _, dims = dcf_judge.rubric()
    good_reply = json.dumps(
        {
            "scores": dict.fromkeys(dims, 4.5),
            "questions": dict.fromkeys(dcf_judge.QUESTIONS, "Answered."),
            "findings": [],
        }
    )
    seen_prompts: list[str] = []

    def fake_complete(prompt: str, *, model: str, **_: Any) -> llm.Completion:
        seen_prompts.append(prompt)
        return llm.Completion(good_reply, model)

    def open_window(_now: object) -> bool:
        return False

    monkeypatch.setattr(llm, "complete", fake_complete)
    monkeypatch.setattr(llm, "agy_complete", fake_complete)
    monkeypatch.setattr(loop, "protected", open_window)

    rc = cli.main(
        [
            "eval",
            "dcf",
            "--db",
            str(db),
            "--ticker",
            "NOW",
            "--judge",
            "claude-opus-5-6",
            "--allow-same-family",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["judge_independence"] == "unknown_author"
    assert "Peers and market context" in seen_prompts[0]
    assert "Exit returns (paid_out, constant shares)" in seen_prompts[0]


def test_grade_run_enforces_family_independence_and_supports_same_family_review_note(
    tmp_path: Path,
) -> None:
    store = kit.store_for(tmp_path, "NOW")
    kit.evidence(store, "NOW")
    source = {
        "assumption_pass": {
            "model": "claude-sonnet-5-6",
            "prose": {"narrative": "Solid growth.", "main_risks": "Competition."},
            "why": {
                "exit_multiple": {
                    "anchor": "Peer median EV/EBITDA",
                    "confidence": "medium",
                }
            },
        }
    }
    row = kit.saved(store, "NOW", ENGINE, DOLLARS, source=source)
    pkt = dcf_judge.packet_run(store, row, on="2026-11-21")
    assert "run:scenarios:expected" in pkt.run_fields
    assert "run:assumption:narrative" in pkt.run_fields
    assert "run:assumption:why:exit_multiple" in pkt.run_fields

    _, dims = dcf_judge.rubric()
    good_reply = json.dumps(
        {
            "scores": dict.fromkeys(dims, 4.5),
            "questions": dict.fromkeys(dcf_judge.QUESTIONS, "Answered."),
            "findings": [],
        }
    )

    # Same family (Opus judging Sonnet) is refused by default
    with pytest.raises(ValueError, match="shares a model family"):
        dcf_judge.grade_run(store, "NOW", "claude-opus-5-6", lambda _p: good_reply, on="2026-11-21")

    # With explicit allow_same_family=True (exploration run), saved as review_note (never cleared)
    note = dcf_judge.grade_run(
        store,
        "NOW",
        "claude-opus-5-6",
        lambda _p: good_reply,
        on="2026-11-21",
        allow_same_family=True,
    )
    assert note["result"] == "review_note"
    assert note["judge_independence"] == "same_family_override"
    assert note["workbook_sha256"] is None and note["run_native"] is True
    # review_note is visible in standing() but NEVER clears the DCF
    held_note = dcf_judge.standing(store, "NOW")
    assert held_note is not None and held_note.result == "review_note"
    assert dcf_judge.run_standing(store, "NOW") is not None
    assert not dcf_judge.is_cleared(store, "NOW")
    # Ungraded / review_note driver DCF is withheld from valuation.compute() for briefs
    v_ungraded = valuation.compute(store, "NOW", dt.date(2026, 11, 21))
    assert "dcf" not in v_ungraded.rows
    assert any("withheld" in g for g in v_ungraded.gaps)

    # accept_p1 can NEVER clear a same-family review_note workbook grade either
    p1_reply = json.dumps(
        {
            "scores": dict.fromkeys(dims, 4.5),
            "questions": dict.fromkeys(dcf_judge.QUESTIONS, "Answered."),
            "findings": [
                {
                    "cell": "run:exit:base:10",
                    "quote": "paid_out",
                    "evidence": ["run:outputs:wacc"],
                    "severity": "P1",
                    "dimension": "returns",
                    "defect": "Needs note.",
                    "effect": "Owner may misread.",
                }
            ],
        }
    )
    dcf_judge.grade_run(
        store,
        "NOW",
        "claude-opus-5-6",
        lambda _p: p1_reply,
        on="2026-11-21",
        allow_same_family=True,
    )
    with pytest.raises(dcf.DcfError, match="no grade in force"):
        dcf_judge.accept_p1(store, "NOW", 1, "Attempt", on="2026-11-21", job=dcf_judge.RUN_JOB)

    # Cross-family (Gemini judging Claude) clears cleanly without any .xlsx export
    cleared = dcf_judge.grade_run(
        store, "NOW", "gemini-4-neon-high", lambda _p: good_reply, on="2026-11-21"
    )
    assert cleared["result"] == "cleared" and cleared["judge_independence"] == "cross_family"
    held_cleared = dcf_judge.standing(store, "NOW")
    assert held_cleared is not None and held_cleared.valid and held_cleared.result == "cleared"
    assert dcf_judge.is_cleared(store, "NOW") is True
    # Once cleared, valuation.compute() exposes the DCF value to briefs
    v_cleared = valuation.compute(store, "NOW", dt.date(2026, 11, 21))
    assert "dcf" in v_cleared.rows
    # Verify run: address verification works in findings
    finding_reply = json.dumps(
        {
            "scores": dict.fromkeys(dims, 4.5),
            "questions": dict.fromkeys(dcf_judge.QUESTIONS, "Answered."),
            "findings": [
                {
                    "cell": "run:exit:base:10",
                    "quote": "paid_out",
                    "evidence": ["run:outputs:wacc"],
                    "severity": "P2",
                    "dimension": "returns",
                    "defect": "Minor presentation note.",
                    "effect": "None.",
                }
            ],
        }
    )
    with_finding = dcf_judge.grade_run(
        store, "NOW", "gemini-4-neon-high", lambda _p: finding_reply, on="2026-11-21"
    )
    assert with_finding["result"] == "cleared" and len(with_finding["findings"]) == 1
    store.close()


def test_w4_flags_large_wc_ratio_jump_and_persistent_other_operating_pct(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "NOW")
    kit.evidence(store, "NOW")
    base_inputs = dict(synthetic.ACV) | {
        "open:inventory_m": 6.0,
        "inventory_pct:1": 0.03,  # >2x jump and >1% of rev delta
        "other_operating_pct:5": -0.01,
        "other_operating_pct:10": 0.01,
    }
    row = dcf.save(
        store, "NOW", "driver:acv", base_inputs, on="2026-11-20", source={"kind": "w4_test"}
    )
    rep = dcf_check.check_run(store, row)
    assert rep.ok  # W4 is a warning flag, never a block
    w4 = [f for f in rep.flags if f.id == "W4"]
    assert any("inventory ratio" in f.words for f in w4)
    assert any("Y5 (-1.0% of rev)" in f.words for f in w4)
    assert any("Y10 (+1.0% of rev)" in f.words for f in w4)
    store.close()
