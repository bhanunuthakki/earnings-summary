"""Unit tests for Shift-Left Wave 3b fixes in ``kernel.dcf_assume``.

Covers all 5 Wave 3b fixes:
1. Enforce ``fcff`` Perpetuity KVD ``terminal_capex_da >= 1.05`` on carried legacy runs
   (including unchanged/omitted/echoed low carried values) and Pass-2 gate repair for ``T3``/``R4``.
2. Report exact failing field name + gate reason(s) in ``save()``, include failing
   ``excluded_peers`` in Pass-2 1-shot text repair, and cleanly drop optional failing
   ``excluded_peers`` entries rather than crashing ``save()``.
3. Auto-refresh stale carried ``cash_m`` from strictly fresher or same-period admitted filing
   liquid cash (preserving explicit ``[p:id]`` same-period overrides, owner overrides, and
   rolled-forward post-IPO balance dates).
4. Engine-accurate Y1 depreciation timing wording in ``driver_prompt()``.
5. Pass-2 driver guardrails (negative cash floor on Bear or Base, Bear ``late_capital_return``
   inversion > 0.5pp) and Pass-1/Pass-2 prompt instructions (25/50/25 weights + expected value,
   partial peer coverage + short own-multiple history, IPO ``balance_date``/``cash_m``/``open:ppe_m``
   consistency).
"""

from __future__ import annotations

import datetime as dt
import json
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from kernel import dcf, dcf_assume, dcf_check, dcf_drivers, dcf_readiness, llm
from kernel.store import KernelStore
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests import dcf_synthetic as synthetic

ON = kit.ON


def _add_fact(
    store: KernelStore,
    ticker: str,
    metric_key: str,
    period_end: str,
    period_type: str,
    value: float,
    *,
    unit: str = "USD",
    currency: str = "USD",
) -> int:
    issuer_id = store.issuer_id(ticker)
    assert issuer_id is not None
    if store.in_transaction:
        store.commit()
    store.begin()
    store.ensure_metrics([{"key": metric_key, "family": "financial", "label": metric_key}])
    doc_id = store.insert_one(
        "documents",
        {"issuer_id": issuer_id, "kind": "sec_annual_report", "source": "sec_edgar"},
    )
    fid = store.insert_one(
        "facts",
        {
            "issuer_id": issuer_id,
            "document_id": doc_id,
            "metric_key": metric_key,
            "period_end": period_end,
            "period_type": period_type,
            "dims_json": "{}",
            "value": value,
            "unit": unit,
            "currency": currency,
            "raw_label": "",
            "kind": "reported",
            "status": "admitted",
            "extractor": "test",
        },
    )
    store.commit()
    return fid


def _add_passage(store: KernelStore, ticker: str, text: str) -> int:
    issuer_id = store.issuer_id(ticker)
    assert issuer_id is not None
    if store.in_transaction:
        store.commit()
    store.begin()
    doc_id = store.insert_one(
        "documents", {"issuer_id": issuer_id, "kind": "sec_annual_report", "source": "sec"}
    )
    pid = store.insert_one(
        "passages",
        {
            "document_id": doc_id,
            "kind": "note",
            "speaker": "",
            "locator_json": "{}",
            "text": text,
        },
    )
    store.commit()
    return pid


def _fcff_answer(
    *,
    terminal_method: str = "Exit multiple",
    terminal_capex_da: Any = 1.10,
    capex_pct_revenue: float = 0.05,
    terminal_growth_g: float = 0.025,
    excluded_peers: dict[str, str] | None = None,
    revision_reason: str | None = None,
    review_reasons: dict[str, str] | None = None,
    omit_tcd: bool = False,
) -> dict[str, Any]:
    records = [
        {
            "field": f,
            "anchor_class": "calculation",
            "anchor": "Steady operating trajectory anchored to business fundamentals.",
            "counter_argument": "Execution risk could shift outcomes lower.",
            "confidence": "medium",
            "observable": "Quarterly filings and segment disclosures.",
        }
        for f in (
            "segments.Core.near_term_growth",
            "segments.New.near_term_growth",
            "near_term_op_margin",
            "terminal_op_margin",
            *(
                ("exit_multiple_y5", "exit_multiple")
                if terminal_method == "Exit multiple"
                else ("terminal_growth_g",)
            ),
        )
    ]
    ans: dict[str, Any] = {
        "segments": {
            "Core": {"near_term_growth": 0.08, "terminal_growth": 0.03},
            "New": {"near_term_growth": 0.08, "terminal_growth": 0.03},
        },
        "near_term_op_margin": 0.22,
        "terminal_op_margin": 0.22,
        "tax_rate": 0.20,
        "capex_pct_revenue": capex_pct_revenue,
        "terminal_method": terminal_method,
        "exit_basis": "EV/EBITDA",
        "exit_multiple_y5": None if terminal_method == "Perpetuity" else 14.0,
        "exit_multiple": 12.0,
        "terminal_growth_g": terminal_growth_g,
        "excluded_peers": excluded_peers or {},
        "owner_conflicts": [],
        "narrative": "Base valuation reflects steady operations.",
        "reasoning": "Key levers remain centered on margin stability and balanced weights.",
        "consensus_comparison": "Consensus estimates are unavailable in this fixture.",
        "assumption_records": records,
        "revision_reason": revision_reason,
        "review_reasons": review_reasons or {},
    }
    if not omit_tcd:
        ans["terminal_capex_da"] = terminal_capex_da
    return ans


# --- Fix 1: Carried legacy fcff terminal_capex_da >= 1.05 & T3/R4 gate repair ----------------


def test_fix1_fcff_carried_legacy_terminal_capex_da_floor_and_gate_repair(tmp_path: Path) -> None:
    legacy_inputs = synthetic.FCFF | {
        "terminal_method": "Perpetuity",
        "terminal_growth_g": 0.03,
        "terminal_capex_da": 0.25,  # carried legacy value below BOUNDS[0]=0.3 and T3=0.85
    }

    # Case 1a: LLM omits terminal_capex_da and does not touch terminal_growth_g -> still floored!
    ans_omitted = _fcff_answer(terminal_method="Perpetuity", omit_tcd=True)
    ans_omitted.pop("terminal_growth_g")
    ans_omitted.pop("terminal_method")
    rd_omitted = dcf_assume._read_fcff(  # pyright: ignore[reportPrivateUsage]
        ans_omitted, legacy_inputs, 1_000.0
    )
    assert float(rd_omitted.changes["terminal_capex_da"]) >= 1.05
    assert "terminal_capex_da" not in rd_omitted.refused
    assert "terminal_capex_da" not in rd_omitted.unproposed

    # Case 1b: LLM echoes legacy 0.25 (below lower bound 0.3) or sends null -> floored & cleaned
    for val in (0.25, None):
        ans_low = _fcff_answer(terminal_method="Perpetuity", terminal_capex_da=val)
        rd_low = dcf_assume._read_fcff(  # pyright: ignore[reportPrivateUsage]
            ans_low, legacy_inputs, 1_000.0
        )
        assert float(rd_low.changes["terminal_capex_da"]) >= 1.05
        assert "terminal_capex_da" not in rd_low.refused
        assert "terminal_capex_da" not in rd_low.unproposed

    # Case 1c: Lowercase legacy terminal_method "perpetuity" still enforces the floor
    rd_lower = dcf_assume._read_fcff(  # pyright: ignore[reportPrivateUsage]
        ans_omitted, legacy_inputs | {"terminal_method": "perpetuity"}, 1_000.0
    )
    assert float(rd_lower.changes["terminal_capex_da"]) >= 1.05

    # Case 1d: Owner override on terminal_capex_da is still respected
    rd_held = dcf_assume._read_fcff(  # pyright: ignore[reportPrivateUsage]
        ans_omitted, legacy_inputs, 1_000.0, held_owner={"terminal_capex_da"}
    )
    assert "terminal_capex_da" not in rd_held.changes

    # Case 1e: End-to-end propose() on carried legacy MBGL-like run clears T3 BLOCK automatically
    with closing(kit.store_for(tmp_path, "MBGL", "R4CO")) as store:
        kit.saved(store, "MBGL", "fcff", legacy_inputs)
        ans_unchanged = _fcff_answer(terminal_method="Perpetuity", terminal_capex_da=0.25)

        def fake_mbgl(_: str) -> llm.Completion:
            return llm.Completion(
                text=json.dumps(ans_unchanged), model="mock", input_tokens=1, output_tokens=1
            )

        prop = dcf_assume.propose(
            store, "MBGL", on=ON, complete=fake_mbgl, review=False, record_calls=False
        )
        assert float(prop["changes"]["terminal_capex_da"]) >= 1.05
        assert "terminal_capex_da" not in prop["refused"]
        saved_row = dcf_assume.save(store, "MBGL", prop, on=ON)
        t3_findings = [f for f in dcf_check.check_run(store, saved_row).findings if f.id == "T3"]
        assert not t3_findings

        # Case 1f: _EDITABLE_GATE_IDS includes T3 and R4, and Pass-2 gate repair gets T3/R4 hint
        assert {"T3", "R4"} <= dcf_assume._EDITABLE_GATE_IDS  # pyright: ignore[reportPrivateUsage]
        kit.saved(store, "R4CO", "fcff", synthetic.FCFF)
        bad_exit = _fcff_answer(
            terminal_method="Exit multiple", terminal_capex_da=0.55, capex_pct_revenue=0.02
        )
        fixed_exit = _fcff_answer(
            terminal_method="Exit multiple",
            terminal_capex_da=1.10,
            capex_pct_revenue=0.06,
            revision_reason="Raised terminal CapEx/D&A and near-term CapEx to clear T3/R4.",
        )
        seen_prompts: list[str] = []
        replies = [json.dumps(bad_exit), json.dumps(bad_exit), json.dumps(fixed_exit)]

        def fake_r4(p: str) -> llm.Completion:
            seen_prompts.append(p)
            idx = min(len(seen_prompts) - 1, len(replies) - 1)
            return llm.Completion(text=replies[idx], model="mock", input_tokens=1, output_tokens=1)

        prop_r4 = dcf_assume.propose(
            store, "R4CO", on=ON, complete=fake_r4, review=True, record_calls=False
        )
        assert len(seen_prompts) >= 3
        assert "terminal_capex_da" in seen_prompts[2] and "capex_pct_revenue" in seen_prompts[2]
        assert prop_r4["audit"]["passes"]["pass2_gate_repair"]["status"] == "applied"
        assert float(prop_r4["changes"]["terminal_capex_da"]) == pytest.approx(1.10)


# --- Fix 2: Actionable save() gate errors & excluded_peers repair / drop ---------------------


def test_fix2_save_gate_error_details_and_excluded_peers_repair_or_drop(tmp_path: Path) -> None:
    with closing(kit.store_for(tmp_path, "NVOX")) as store:
        kit.saved(store, "NVOX", "fcff", synthetic.FCFF)
        clean = _fcff_answer(
            terminal_method="Exit multiple",
            terminal_capex_da=1.10,
            excluded_peers={"LLY": "Higher growth trajectory makes peer multiple less comparable."},
        )

        # 2a: save() reports exact failing field name and gate reason(s) on tampered required text
        def fake_clean(_: str) -> llm.Completion:
            return llm.Completion(
                text=json.dumps(clean), model="mock", input_tokens=1, output_tokens=1
            )

        prop_ok = dcf_assume.propose(
            store, "NVOX", on=ON, complete=fake_clean, review=False, record_calls=False
        )
        tampered = {
            **prop_ok,
            "prose": {**prop_ok["prose"], "narrative": "Revenue reached $999 million last year."},
        }
        with pytest.raises(dcf.DcfError) as exc_info:
            dcf_assume.save(store, "NVOX", tampered, on=ON)
        err = str(exc_info.value)
        assert "no longer passes the gate" in err
        assert "prose.narrative" in err
        assert "uncited_figure" in err

        # 2b: save() cleanly drops optional failing excluded_peers instead of crashing
        with_bad_peer = {
            **prop_ok,
            "excluded_peers": {
                "LLY": "Higher growth trajectory makes peer multiple less comparable.",
                "PFE": "Trades at 42x earnings with shrinking revenue.",  # uncited 42x
            },
        }
        saved_row = dcf_assume.save(store, "NVOX", with_bad_peer, on=ON)
        saved_ep = json.loads(saved_row["detail_json"])["source"]["assumption_pass"][
            "excluded_peers"
        ]
        assert saved_ep == {"LLY": "Higher growth trajectory makes peer multiple less comparable."}
        assert "PFE" not in saved_ep

        # 2c: propose(review=True) 1-shot text repair includes failing excluded_peers and fixes it
        bad_ep_ans = _fcff_answer(
            terminal_method="Exit multiple",
            terminal_capex_da=1.10,
            excluded_peers={"PFE": "Trades at 42x earnings with shrinking revenue."},
        )
        repaired_ep_json = json.dumps(
            {
                "excluded_peers": {
                    "PFE": "Different mature pharmaceutical profile and declining sales."
                }
            }
        )
        prompts_seen: list[str] = []
        replies_ep = [json.dumps(bad_ep_ans), json.dumps(bad_ep_ans), repaired_ep_json]

        def fake_ep_repair(p: str) -> llm.Completion:
            prompts_seen.append(p)
            idx = min(len(prompts_seen) - 1, len(replies_ep) - 1)
            return llm.Completion(
                text=replies_ep[idx], model="mock", input_tokens=1, output_tokens=1
            )

        prop_rep = dcf_assume.propose(
            store, "NVOX", on=ON, complete=fake_ep_repair, review=True, record_calls=False
        )
        assert len(prompts_seen) == 3
        assert "failing_excluded_peers" in prompts_seen[2]
        assert prop_rep["excluded_peers"] == {
            "PFE": "Different mature pharmaceutical profile and declining sales."
        }
        assert prop_rep["record_issues"] == []
        dcf_assume.save(store, "NVOX", prop_rep, on=ON)

        # 2d: If repair still fails on excluded_peers, propose() drops it cleanly & save() succeeds
        bad_ep_ans2 = _fcff_answer(
            terminal_method="Exit multiple",
            terminal_capex_da=1.10,
            capex_pct_revenue=0.06,
            excluded_peers={"PFE": "Trades at 42x earnings with shrinking revenue."},
        )
        still_bad = json.dumps({"excluded_peers": {"PFE": "Still trades at 55x forward earnings."}})
        replies_still_bad = [json.dumps(bad_ep_ans2), json.dumps(bad_ep_ans2), still_bad]
        calls = {"n": 0}

        def fake_ep_unfixed(_: str) -> llm.Completion:
            idx = min(calls["n"], len(replies_still_bad) - 1)
            calls["n"] += 1
            return llm.Completion(
                text=replies_still_bad[idx], model="mock", input_tokens=1, output_tokens=1
            )

        prop_dropped = dcf_assume.propose(
            store, "NVOX", on=ON, complete=fake_ep_unfixed, review=True, record_calls=False
        )
        assert "excluded_peers" not in prop_dropped
        assert any("excluded_peers.PFE was left out" in a for a in prop_dropped["advisories"])
        assert prop_dropped["record_issues"] == []
        assert dcf_assume.save(store, "NVOX", prop_dropped, on=ON)["id"]


# --- Fix 3: Auto-refresh stale carried cash_m from admitted filing liquid cash ---------------


def test_fix3_auto_refresh_stale_carried_cash_m(tmp_path: Path) -> None:
    with closing(kit.store_for(tmp_path, "ONON", "SAME", "IPO1")) as store:
        # 3a: Real fcff run (uses source["balance_as_of"], NO balance_date) with strictly fresher
        # filing (2026-03-31 > balance_as_of 2025-12-31) refreshes cash_m cleanly
        f_cash = _add_fact(
            store,
            "ONON",
            "fin:cash_and_equivalents",
            "2026-03-31",
            "Q1",
            500e6,
            unit="CHF",
            currency="CHF",
        )
        f_sti = _add_fact(
            store,
            "ONON",
            "fin:short_term_investments",
            "2026-03-31",
            "Q1",
            150e6,
            unit="CHF",
            currency="CHF",
        )
        stale_inputs = synthetic.FCFF | {
            "fiscal_year_end": dt.date(2026, 12, 31).toordinal(),
            "valuation_date": dt.date(2026, 5, 15).toordinal(),
            "cash_m": 400.0,
        }
        stale_src = {"balance_as_of": "2025-12-31"}
        chgs, reasons, ffacts = dcf_assume.refresh_cash_changes(
            store, "ONON", stale_inputs, stale_src, set(), "2026-05-15", engine="fcff"
        )
        assert float(chgs["cash_m"]) == pytest.approx(650.0)
        assert f"[f:{f_cash}]" in reasons["cash_m"] and f"[f:{f_sti}]" in reasons["cash_m"]
        assert f"[f:{f_cash}]" in ffacts["cash_m"] and f"[f:{f_sti}]" in ffacts["cash_m"]

        # Coupled driver:* run MUST NOT advance cash_m alone ahead of balance_date/debt/ytd:quarters
        driver_stale = stale_inputs | {"balance_date": dt.date(2025, 12, 31).toordinal()}
        chgs_drv, _, _ = dcf_assume.refresh_cash_changes(
            store, "ONON", driver_stale, {}, set(), "2026-05-15", engine="driver:units_dtc"
        )
        assert chgs_drv == {}

        # Owner override is honored even when filing is strictly fresher
        chgs_own, _, _ = dcf_assume.refresh_cash_changes(
            store, "ONON", stale_inputs, stale_src, {"cash_m"}, "2026-05-15", engine="fcff"
        )
        assert chgs_own == {}

        # End-to-end propose() puts refreshed cash_m into Pass-1 context and save() persists it
        kit.saved(store, "ONON", "fcff", stale_inputs, source=stale_src)
        captured: list[str] = []
        ans_on = _fcff_answer(terminal_method="Exit multiple", terminal_capex_da=1.10)

        def fake_on(p: str) -> llm.Completion:
            captured.append(p)
            return llm.Completion(
                text=json.dumps(ans_on), model="mock", input_tokens=1, output_tokens=1
            )

        prop_on = dcf_assume.propose(
            store, "ONON", on="2026-05-15", complete=fake_on, review=False, record_calls=False
        )
        assert '"cash_m": 650.0' in captured[0]
        assert f"[f:{f_cash}]" in captured[0]
        assert float(prop_on["synced_changes"]["cash_m"]) == pytest.approx(650.0)
        saved_on = dcf_assume.save(store, "ONON", prop_on, on="2026-05-15")
        saved_detail = json.loads(saved_on["detail_json"])
        assert saved_detail["inputs"]["cash_m"] == pytest.approx(650.0)
        assert f"[f:{f_cash}]" in saved_detail["source"]["from_facts"]["cash_m"]
        assert f"[f:{f_sti}]" in saved_detail["source"]["from_facts"]["cash_m"]

        # 3b: Same-period carried cash > 1.05 * filing_liquid_cash without [p:id] -> refreshes
        # (including on coupled driver:* runs since period matches balance_date)
        _add_fact(store, "SAME", "fin:cash_and_equivalents", "2025-12-31", "FY", 600e6)
        f_mkt = _add_fact(
            store, "SAME", "fin:marketable_securities_non_current", "2025-12-31", "FY", 200e6
        )
        pid_cash = _add_passage(
            store, "SAME", "Note 4: Restricted and unrestricted cash equivalents total $950m."
        )
        same_in = synthetic.FCFF | {
            "balance_date": dt.date(2025, 12, 31).toordinal(),
            "cash_m": 950.0,  # > 1.05 * 800m
        }
        chgs_same, _, _ = dcf_assume.refresh_cash_changes(
            store, "SAME", same_in, {}, set(), "2026-03-01", engine="driver:units_dtc"
        )
        assert float(chgs_same["cash_m"]) == pytest.approx(800.0)

        # Strategic investments double-count guard excludes cited marketable_securities_non_current
        strat_src = {"from_facts": {"strategic_investments_m": f"[f:{f_mkt}]"}}
        chgs_nodbl, _, ffacts_nodbl = dcf_assume.refresh_cash_changes(
            store,
            "SAME",
            same_in | {"strategic_investments_m": 200.0},
            strat_src,
            set(),
            "2026-03-01",
            engine="driver:units_dtc",
        )
        assert float(chgs_nodbl["cash_m"]) == pytest.approx(600.0)
        assert f"[f:{f_mkt}]" not in ffacts_nodbl["cash_m"]

        # Same-period verified [p:id] citation in carried why["cash_m"] is NEVER overwritten
        src_with_p = {
            "assumption_pass": {
                "why": {
                    "cash_m": {
                        "anchor": f"Note 4 confirms total liquid cash balance [p:{pid_cash}]."
                    }
                }
            }
        }
        chgs_keep, _, _ = dcf_assume.refresh_cash_changes(
            store, "SAME", same_in, src_with_p, set(), "2026-03-01", engine="driver:units_dtc"
        )
        assert chgs_keep == {}

        # 3c: Rolled-forward post-IPO balance_as_of (real fcff, newer than 10-Q) is NOT clobbered
        _add_fact(store, "IPO1", "fin:cash_and_equivalents", "2026-03-31", "Q1", 300e6)
        ipo_in = synthetic.FCFF | {"cash_m": 2_500.0}
        chgs_ipo, _, _ = dcf_assume.refresh_cash_changes(
            store,
            "IPO1",
            ipo_in,
            {"balance_as_of": "2026-06-30"},
            set(),
            "2026-07-15",
            engine="fcff",
        )
        assert chgs_ipo == {}


# --- Fix 4: Y1 Depreciation Timing Prompt Trap -----------------------------------------------


def test_fix4_y1_depreciation_timing_prompt_wording() -> None:
    capex_spec = dcf_drivers.load_spec("META")
    assert capex_spec is not None
    p_capex = dcf_assume.driver_prompt("META", "evidence", "driver:capacity_capex", capex_spec)
    assert "charges itself from the capex you propose" not in p_capex
    assert "depreciation_rate * beginning-of-year PP&E" in p_capex
    assert "Y1 D&A = depreciation_rate:1 * open:ppe_m" in p_capex
    assert (
        "same-year CapEx enters PP&E at year-end and begins depreciating the following year"
        in p_capex
    )

    acv_spec = dcf_drivers.load_spec("NOW")
    assert acv_spec is not None
    p_acv = dcf_assume.driver_prompt("NOW", "evidence", "driver:acv", acv_spec)
    assert "Y1 D&A = depreciation_rate:1 * open:ppe_m" not in p_acv


# --- Fix 5: Pass-2 Driver Guardrails & Prompt Instructions -----------------------------------


def test_fix5_pass2_driver_guardrails_and_prompt_instructions() -> None:
    # 5a: Negative cash floor on Bear alone (Base positive) triggers flag + warning
    diag_bear_neg: dict[str, Any] = {
        "base_min_cash": {"year": 2, "cash_m": 150.0},
        "bear_negative_cash_years": [{"year": 3, "cash_m": -420.5}],
        "terminal_checks": {"late_capital_return": {"bear": 0.14, "base": 0.18, "bull": 0.24}},
    }
    flags_neg, warns_neg = dcf_assume._review_flags(  # pyright: ignore[reportPrivateUsage]
        {}, diag_bear_neg, []
    )
    assert "negative_cash_floor" in flags_neg
    assert "bear_capital_efficiency_inversion" not in flags_neg
    assert any("eliminated negative cash years" in w for w in warns_neg)
    assert any("bear year 3: -420.5m" in w for w in warns_neg)

    # 5b: Bear late_capital_return > Base by > 0.5pp triggers inversion flag + warning
    diag_inv: dict[str, Any] = {
        "base_min_cash": {"year": 1, "cash_m": 500.0},
        "terminal_checks": {"late_capital_return": {"bear": 0.24, "base": 0.22, "bull": 0.28}},
    }
    flags_inv, warns_inv = dcf_assume._review_flags(  # pyright: ignore[reportPrivateUsage]
        {}, diag_inv, []
    )
    assert "bear_capital_efficiency_inversion" in flags_inv
    assert "negative_cash_floor" not in flags_inv
    assert any("lower utilization / stranded capacity" in w for w in warns_inv)

    # Within 0.5pp tolerance (+0.4pp) does NOT trigger inversion flag
    diag_within: dict[str, Any] = {
        "base_min_cash": {"year": 1, "cash_m": 500.0},
        "terminal_checks": {"late_capital_return": {"bear": 0.224, "base": 0.220, "bull": 0.28}},
    }
    flags_ok, _ = dcf_assume._review_flags(  # pyright: ignore[reportPrivateUsage]
        {}, diag_within, []
    )
    assert "bear_capital_efficiency_inversion" not in flags_ok

    # 5c: _review_prompt surfaces warnings + partial peer coverage advisory + prompt guardrails
    peer_with = dcf_assume._Peer(  # pyright: ignore[reportPrivateUsage]
        dcf_readiness.Peer("RKLB", 45.0, "[s:1]", ""), "FY ending 2027-12-31"
    )
    peer_none = dcf_assume._Peer(  # pyright: ignore[reportPrivateUsage]
        dcf_readiness.Peer("ASTS", None, "", ""), "FY period not stored"
    )
    ev = dcf_assume._Evidence("", (), (peer_with, peer_none))  # pyright: ignore[reportPrivateUsage]
    diag_both: dict[str, Any] = {
        "base_min_cash": {"year": 2, "cash_m": -125.0},
        "terminal_checks": {"late_capital_return": {"bear": 0.25, "base": 0.20, "bull": 0.30}},
    }
    p2 = dcf_assume._review_prompt(  # pyright: ignore[reportPrivateUsage]
        "SPCX", "pass1", {}, diag_both, [], ev
    )
    assert "eliminated negative cash years" in p2
    assert "lower utilization / stranded capacity" in p2
    assert "bear_capital_efficiency_inversion" in p2
    assert "negative_cash_floor" in p2
    assert "ASTS" in p2 and "lacking multiples on file" in p2

    # 5d: Pass-1 (FCFF + driver) and Pass-2 prompts include scenario weights/expected value,
    # partial peer coverage, short own-multiple history, and IPO balance_date consistency.
    p1_fcff = dcf_assume.prompt("SPCX", "evidence", ["Core"])
    spec = dcf_drivers.load_spec("META")
    assert spec is not None
    p1_drv = dcf_assume.driver_prompt("SPCX", "evidence", "driver:capacity_capex", spec)
    for text in (p1_fcff, p1_drv, p2):
        assert "25/50/25" in text
        assert "probability-weighted expected value" in text
        assert "curated peers lacking multiples on file" in text
        assert "own multiple history is too short to test" in text
        assert "balance_date" in text and "cash_m" in text and "open:ppe_m" in text

    # 5e: _reconcile_prose_prompt receives post-Pass-2 review_warnings as WARNING bullets
    rec_p = dcf_assume._reconcile_prose_prompt(  # pyright: ignore[reportPrivateUsage]
        "SPCX",
        ["bear:capex:y1"],
        {"narrative": "old"},
        diag_both,
        {},
        ["negative_cash_floor"],
        warns_neg,
    )
    assert "- WARNING:" in rec_p and "eliminated negative cash years" in rec_p
