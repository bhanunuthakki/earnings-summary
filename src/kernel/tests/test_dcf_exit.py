"""Tests for Option B (paid_out) Exit IRR, Year-5/10 multiples, run-native checks, and judge."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

from kernel import artifacts, dcf, dcf_check, dcf_drivers, dcf_exit, dcf_judge, valuation
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests import dcf_synthetic as synthetic

ENGINE = "driver:acv"
DOLLARS = {
    k: v for k, v in synthetic.ACV.items() if k not in ("adr_ratio", "fx_to_usd")
} | kit.year_to_date()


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


def test_driver_paid_out_pe_uses_gaap_earnings_and_opening_interest_only() -> None:
    inputs = {
        **DOLLARS,
        "price": 342.59,
        "adr_ratio": 5.0,
        "fx_to_usd": 0.1,
        "cash_m": 500.0,
        "strategic_investments_m": 600.0,
        "total_debt_m": 250.0,
        "cost_of_debt": 0.04,
        "cash_yield": 0.03,
        "cash_yield:10": 0.05,
        "bear:exit_multiple_y5": 12.0,
        "base:exit_multiple_y5": 15.0,
        "bull:exit_multiple_y5": 18.0,
    }
    out = dcf_drivers.acv(inputs)
    rows = [{**r, "cash": 50_000.0, "net_income": 10_000.0} for r in out["rows"]]
    packet = dcf_exit.paid_out(inputs, rows, "base", out["wacc"])
    for horizon, yield_ in ((5, 0.03), (10, 0.05)):
        exit_ = packet[str(horizon)]
        row = rows[horizon - 1]
        equity = row["ebitda"] * exit_["exit_multiple"] + 500 + 600 - 250
        earnings = (row["ebit"] + 500 * yield_ - 250 * 0.04) * (1 - row["tax_rate"])
        assert exit_["exit_equity_m"] == pytest.approx(equity)
        assert exit_["implied_exit_pe"] == pytest.approx(equity / earnings)
        assert exit_["implied_exit_pe"] == out["exit"]["base"][str(horizon)]["implied_exit_pe"]
        assert exit_["flows"][0] == pytest.approx([0, -342.59 / 0.5 * inputs["diluted_shares_m"]])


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
        "bear:exit_multiple_y5": 10.0,
        "base:exit_multiple_y5": 16.0,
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

    _, _, weights = dcf_judge.rubric()
    good_reply = json.dumps(
        {
            "scores": dict.fromkeys(weights, 1.0),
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

    _, _, weights = dcf_judge.rubric()
    good_reply = json.dumps(
        {
            "scores": dict.fromkeys(weights, 1.0),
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
            "scores": dict.fromkeys(weights, 1.0),
            "questions": dict.fromkeys(dcf_judge.QUESTIONS, "Answered."),
            "findings": [
                {
                    "cell": "run:exit:base:10",
                    "quote": "paid_out",
                    "evidence": ["run:outputs:wacc"],
                    "severity": "P1",
                    "dimension": "terminal_value_and_lifecycle_returns",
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
            "scores": dict.fromkeys(weights, 1.0),
            "questions": dict.fromkeys(dcf_judge.QUESTIONS, "Answered."),
            "findings": [
                {
                    "cell": "run:exit:base:10",
                    "quote": "paid_out",
                    "evidence": ["run:outputs:wacc"],
                    "severity": "P2",
                    "dimension": "terminal_value_and_lifecycle_returns",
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
    base_inputs = dict(DOLLARS) | {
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


def test_paid_out_fcfe_exact_irr_moic_distinct_y5_and_guards() -> None:
    """Numeric verification of Option B paid-out Exit IRR for platform_fcfe."""
    # Exact hand-solvable 10% IRR stream: invest $1,000 (price 10 x 100 shares), collect $100/yr
    # FCFE, exit at 10x net_income=$100 ($1,000 exit equity) -> exact IRR = 10.0%, Y5 MOIC = 1.5x.
    rows = [{"year": y, "fcfe": 100.0, "net_income": 100.0} for y in range(1, 11)]
    inputs = {"price": 10.0, "shares": 100.0, "exit_pe": 10.0}
    out = dcf_exit.paid_out_fcfe(inputs, rows)
    assert out["5"]["irr"] == pytest.approx(0.10, abs=1e-6)
    assert out["5"]["moic"] == pytest.approx(1.50, abs=1e-6)
    assert out["5"]["basis_label"] == "P/E" and out["5"]["exit_multiple"] == 10.0
    assert out["10"]["irr"] == pytest.approx(0.10, abs=1e-6)
    assert out["10"]["moic"] == pytest.approx(2.00, abs=1e-6)
    assert out["5"]["implied_exit_pe"] == out["10"]["implied_exit_pe"] == 10.0
    # Verify NPV at returned IRR is zero
    for h in ("5", "10"):
        r = out[h]["irr"]
        npv = sum(a / (1.0 + r) ** t for t, a in out[h]["flows"])
        assert npv == pytest.approx(0.0, abs=1e-5)

    # Distinct exit_pe_y5 overrides base exit_pe only at Y5; even works if base exit_pe is absent.
    distinct = dcf_exit.paid_out_fcfe(
        {"price": 10.0, "shares": 100.0, "exit_pe_y5": 15.0, "exit_pe": 10.0}, rows
    )
    assert distinct["5"]["exit_multiple"] == 15.0 and distinct["10"]["exit_multiple"] == 10.0
    assert distinct["5"]["moic"] == pytest.approx(2.00, abs=1e-6)
    assert distinct["5"]["irr"] > distinct["10"]["irr"]

    y5_only = dcf_exit.paid_out_fcfe({"price": 10.0, "shares": 100.0, "exit_pe_y5": 12.0}, rows)
    assert set(y5_only) == {"5"} and y5_only["5"]["exit_multiple"] == 12.0

    # Non-positive net income yields irr=None, moic=None with explicit reason.
    neg_rows = [{"year": y, "fcfe": 10.0, "net_income": -5.0} for y in range(1, 11)]
    guarded = dcf_exit.paid_out_fcfe(inputs, neg_rows)
    assert guarded["5"]["irr"] is None and guarded["5"]["irr_reason"] == "non_positive_net_income"
    assert guarded["5"]["moic"] is None


def test_platform_cases_hold_each_exit_pe_constant() -> None:
    inputs = {**synthetic.PLATFORM, "exit_pe_y5": 12.0, "exit_pe": 15.0}
    result = dcf.run("platform_fcfe", inputs)
    exits = result["outputs"]["exit"]
    assert set(exits) == {"bear", "base", "bull"}
    for case in exits.values():
        assert case["5"]["exit_multiple"] == 12.0
        assert case["10"]["exit_multiple"] == 15.0
    assert exits["bear"]["10"]["exit_equity_m"] < exits["bull"]["10"]["exit_equity_m"]


def test_paid_out_fcff_exact_irr_fx_stub_sbc_and_perpetuity() -> None:
    """Numeric verification of Option B paid-out Exit IRR for fcff across FX/ADR, stub timing,
    YTD FCF subtraction, ex-SBC exit multiple ramp, Perpetuity, and guards."""
    # 1. Undated exact 10% IRR check with FX/ADR conversion:
    #    USD price = $20, adr_ratio = 2.0, fx_to_usd = 0.5 -> local_price = 20 / (2 * 0.5) = 20.0.
    #    100 shares -> purchase = -2,000 local. Cash 200 @ 5%, debt 0, tax 20% -> +8 after-tax int.
    #    FCF = 192/yr -> payout = 200/yr. EBITDA post-SBC = 180, exit 10x -> EV = 1,800,
    #    exit equity = 1,800 + 200 = 2,000 -> exact 10.0% IRR at Y5 & Y10!
    rows = [
        {"year": y, "revenue": 1000.0, "ebit": 150.0, "da": 50.0, "fcf": 192.0}
        for y in range(1, 11)
    ]
    base_f: dict[str, Any] = {
        "price": 20.0,
        "adr_ratio": 2.0,
        "fx_to_usd": 0.5,
        "diluted_shares_m": 100.0,
        "cash_m": 200.0,
        "total_debt_m": 0.0,
        "cash_yield": 0.05,
        "cost_of_debt": 0.0,
        "tax_rate": 0.20,
        "terminal_method": "Exit Multiple",
        "terminal_basis": "EBITDA",
        "exit_multiple": 10.0,
        "margin_basis": "ex_sbc",
        "near_sbc_pct": 0.02,  # 20 on 1000 rev -> ebit_post = 130, EBITDA = 180
        "terminal_sbc_pct": 0.02,
        "ytd:fcf_m": 999.0,  # MUST be ignored when undated!
    }
    undated = dcf_exit.paid_out_fcff(base_f, rows, wacc=0.10)
    assert undated["5"]["irr"] == pytest.approx(0.10, abs=1e-6)
    assert undated["5"]["moic"] == pytest.approx(1.50, abs=1e-6)
    assert undated["10"]["irr"] == pytest.approx(0.10, abs=1e-6)
    assert undated["10"]["moic"] == pytest.approx(2.00, abs=1e-6)
    assert undated["5"]["implied_exit_pe"] == pytest.approx(2000 / (130 * 0.8 + 8))
    assert undated["10"]["implied_exit_pe"] == pytest.approx(2000 / (130 * 0.8 + 8))

    # 2. Dated stub (0.5 yr left) + YTD FCF deduction + ex-SBC ramp (4% near -> 0% term -> 2.222% at Y5):
    val_day = dt.date(2026, 7, 2).toordinal()
    fye_day = val_day + 183  # ~0.501 yr
    dated_f = {
        **base_f,
        "valuation_date": val_day,
        "fiscal_year_end": fye_day,
        "ytd:fcf_m": 92.0,  # leaves 100 FCF + 0.501 * 8 = 104.01 in stub year
        "near_sbc_pct": 0.04,
        "terminal_sbc_pct": 0.00,
        "exit_multiple_y5": 12.0,
    }
    dated = dcf_exit.paid_out_fcff(dated_f, rows, wacc=0.10)
    # Y5 SBC rate = 0.04 + (0 - 0.04) * 4 / 9 = 0.022222..., ebit_post = 127.778, EBITDA = 177.778
    expected_y5_ev = 12.0 * (150.0 - (0.04 - 0.04 * 4 / 9) * 1000.0 + 50.0)
    assert dated["5"]["exit_ev_m"] == pytest.approx(expected_y5_ev, rel=1e-6)
    assert dated["5"]["implied_exit_pe"] == pytest.approx(
        (expected_y5_ev + 200) / ((expected_y5_ev / 12 - 50) * 0.8 + 8)
    )
    assert dated["5"]["flows"][1][1] == pytest.approx(
        (192.0 - 92.0) + (183 / dcf_exit.DAYS) * 8.0, rel=1e-5
    )
    assert dated["5"]["holding_years"] == pytest.approx(183 / dcf_exit.DAYS + 4.0, rel=1e-6)
    for h in ("5", "10"):
        r = dated[h]["irr"]
        assert r is not None
        assert sum(a / (1.0 + r) ** t for t, a in dated[h]["flows"]) == pytest.approx(0.0, abs=1e-3)

    # 3. Perpetuity branch + wacc <= g guard
    perp_f = {**base_f, "terminal_method": "Perpetuity", "terminal_growth_g": 0.03}
    perp = dcf_exit.paid_out_fcff(perp_f, rows, wacc=0.10)
    assert perp["5"]["basis_label"] == "Perpetuity" and perp["5"]["exit_multiple"] is None
    assert perp["5"]["exit_ev_m"] == pytest.approx(192.0 * 1.03 / 0.07, rel=1e-6)
    assert perp["5"]["irr"] is not None
    assert dcf_exit.paid_out_fcff(perp_f, rows, wacc=0.03) == {}  # wacc <= g skipped

    # 4. Non-positive exit EV guard
    neg_rows = [
        {"year": y, "revenue": 100.0, "ebit": -50.0, "da": 5.0, "fcf": -40.0} for y in range(1, 11)
    ]
    neg = dcf_exit.paid_out_fcff(base_f, neg_rows, wacc=0.10)
    assert neg["5"]["irr"] is None and neg["5"]["irr_reason"] == "non_positive_exit_ev"


def test_fcff_cases_shift_a_discrete_year5_multiple_and_keep_the_irrs_in_order() -> None:
    inputs = synthetic.FCFF | {"exit_multiple_y5": 18.0}
    run = dcf.run("fcff", inputs)
    exits = run["outputs"]["exit"]
    multiples = {c: [exits[c][h]["exit_multiple"] for h in ("5", "10")] for c in exits}
    assert multiples == {"bear": [16.0, 12.0], "base": [18.0, 14.0], "bull": [20.0, 16.0]}
    for horizon in ("5", "10"):
        for name in ("irr", "moic", "implied_exit_pe"):
            bear, base, bull = (exits[c][horizon][name] for c in ("bear", "base", "bull"))
            assert bear < base < bull, (horizon, name)
    for case, moved in (("bear", dcf.BEAR_SEED), ("base", {}), ("bull", dcf.BULL_SEED)):
        # each horizon reads its own multiple, on that year's EBITDA after stock compensation
        shifted = dcf.shift("fcff", run["inputs"], case, moved)
        rows = dcf.fcff(shifted)["rows"]
        near, term = shifted["near_sbc_pct"], shifted["terminal_sbc_pct"]
        for horizon, key in ((5, "exit_multiple_y5"), (10, "exit_multiple")):
            row = rows[horizon - 1]
            sbc = near + (term - near) * (horizon - 1) / 9
            ebitda = row["ebit"] + row["da"] - sbc * row["revenue"]
            assert exits[case][str(horizon)]["exit_ev_m"] == pytest.approx(shifted[key] * ebitda)

    plain = dcf.run("fcff", synthetic.FCFF)["outputs"]
    assert run["outputs"]["value_per_share"] == plain["value_per_share"]  # no fair value moves
    for case in exits:
        assert exits[case]["10"] == plain["exit"][case]["10"]
        assert exits[case]["5"]["irr"] > plain["exit"][case]["5"]["irr"]  # 14x before, 18x now


def test_dcf_edit_adds_and_drops_the_year5_multiple_of_an_fcff_run(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "ACME")
    kit.saved(store, "ACME", "fcff", synthetic.FCFF)
    for text, held, shown in (("18", 18.0, 18.0), ("", None, 14.0)):
        row = dcf.edit(store, "ACME", {"exit_multiple_y5": text}, on=kit.ON, preview=False)
        assert isinstance(row, sqlite3.Row)
        detail = json.loads(row["detail_json"])
        assert detail["inputs"].get("exit_multiple_y5") == held
        assert detail["outputs"]["exit"]["base"]["5"]["exit_multiple"] == shown
    with pytest.raises(dcf.DcfError, match="unknown input 'base:exit_multiple_y5'"):
        dcf.edit(store, "ACME", {"base:exit_multiple_y5": "18"}, on=kit.ON, preview=True)
    store.close()


@pytest.mark.parametrize(("method", "read"), [("Exit multiple", True), ("Perpetuity", False)])
def test_an_fcff_run_holds_its_exit_multiples_only_when_the_model_reads_them(
    method: str, read: bool
) -> None:
    inputs = synthetic.FCFF | {"exit_multiple_y5": 18.0, "terminal_method": method}
    held = artifacts.dcf_held({"engine": "fcff", "inputs": inputs, "outputs": {}})
    assert ("exit_multiple" in held, "exit_multiple_y5" in held) == (read, read)
