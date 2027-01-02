"""The run-native blind DCF judge: packet construction, finding verification, grading,
standing/invalidation, P1 acceptance, and reader/CLI surfacing. No test calls an LLM."""

from __future__ import annotations

import json
import runpy
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any, cast

import pytest

from kernel import __main__ as cli
from kernel import dcf, dcf_assume, dcf_judge, lens_cli, llm, loop, modeleval, reader, reader_v4
from kernel.store import KernelStore
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests import dcf_synthetic as synthetic

ROOT = Path(__file__).resolve().parents[3]
DAY = kit.ON
JUDGE = "gemini-9-judge-high"
WRITER = "claude-writer-7"
BUILD_LOG = "The first draft failed the gate and a second pass repaired it"
INPUTS = {
    k: v for k, v in synthetic.ACV.items() if k not in ("adr_ratio", "fx_to_usd")
} | kit.year_to_date()
TEXT, THRESHOLD, WEIGHTS = dcf_judge.rubric()
DIMENSIONS = tuple(WEIGHTS)


def _reply(*findings: dict[str, Any], scores: Any = None, **more: Any) -> str:
    held: dict[str, Any] = {**dict.fromkeys(DIMENSIONS, 1.0), **(scores or {})}
    questions = dict.fromkeys(dcf_judge.QUESTIONS, "Answered.")
    return json.dumps({"scores": held, "questions": questions, "findings": findings} | more)


def _p1(packet: dcf_judge.Packet) -> dict[str, Any]:
    return {
        "cell": "run:inputs:cash_m",
        "quote": packet.run_fields["run:inputs:cash_m"],
        "evidence": ["run:outputs:value_per_share"],
        "severity": "P1",
        "dimension": "driver_and_operating_trajectory",
        "defect": "Cash balance lacks debt footnote detail.",
        "effect": "Owner cannot verify restricted cash.",
    }


class _Judge:
    def __init__(self, *replies: str | Exception) -> None:
        self.replies, self.asked = list(replies), list[str]()

    def __call__(self, prompt: str) -> str:
        self.asked.append(prompt)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _never(prompt: str) -> str:
    raise AssertionError("no judge call was expected")


def _saved(store: KernelStore, *, source: dict[str, Any] | None = None) -> sqlite3.Row:
    src = (
        {"note": BUILD_LOG, "assumption_pass": {"model": WRITER, "log": BUILD_LOG}}
        if source is None
        else source
    )
    return kit.saved(store, "NOW", "driver:acv", INPUTS, source=src)


@pytest.fixture
def own(tmp_path: Path) -> Iterator[KernelStore]:
    store = kit.store_for(tmp_path, "NOW")
    kit.evidence(store, "NOW")
    _saved(store)
    yield store
    store.close()


def _grade(store: KernelStore, *replies: str | Exception, **more: Any) -> dict[str, Any]:
    return dcf_judge.grade_run(store, "NOW", JUDGE, _Judge(*replies), on=DAY, **more)


def _standing(store: KernelStore) -> dcf_judge.Standing:
    held = dcf_judge.standing(store, "NOW")
    assert held is not None
    return held


def _new_price(store: KernelStore) -> None:
    day = "2026-11-24"
    row = {
        "series_key": "price:NOW",
        "ticker": "NOW",
        "kind": "price",
        "observed_on": day,
        "value": 33.0,
        "unit": "USD",
        "currency": "USD",
        "publisher": "test",
        "captured_at": f"{day}T00:00:00+00:00",
        "detail_json": None,
        "supersedes_id": None,
    }
    store.add_series([row])
    dcf.refresh(store, "NOW", on=day)
    if store.in_transaction:
        store.commit()


def _lever(store: KernelStore) -> None:
    key = next(k for k in INPUTS if k.startswith("base:") and ":y" in k)
    dcf.edit(store, "NOW", {key: str(INPUTS[key] * 1.01)}, on="2026-11-24")


def test_packet_is_blind_and_includes_inputs_outputs_exit_and_peers(own: KernelStore) -> None:
    row = dcf.latest(own, "NOW")
    assert row is not None
    p = dcf_judge.packet_run(own, row, on=DAY)
    assert WRITER not in p.text and BUILD_LOG not in p.text
    assert "run:inputs:cash_m" in p.run_fields
    assert "run:outputs:value_per_share" in p.run_fields
    assert "run:scenarios:base" in p.run_fields
    assert "run:exit:base:10" in p.run_fields
    assert "Peers and market context" in p.text


@pytest.mark.parametrize(
    ("engine", "inputs", "conversion", "shares_key"),
    [
        ("fcff", {**synthetic.FCFF, "adr_ratio": 5.0, "fx_to_usd": 0.10}, 0.5, "diluted_shares_m"),
        ("platform_fcfe", synthetic.PLATFORM, 1.0, "shares"),
    ],
)
def test_saved_non_driver_cases_emit_both_exit_horizons(
    tmp_path: Path, engine: str, inputs: dict[str, Any], conversion: float, shares_key: str
) -> None:
    fresh = {**inputs, "price": 342.59}
    with closing(kit.store_for(tmp_path, "ACME")) as store:
        old = kit.saved(store, "ACME", engine, {**inputs, "price": 348.11}, on="2026-11-19")
        row = kit.saved(store, "ACME", engine, fresh)
        detail, previous = dcf.detail_of(row), dcf.detail_of(old)
        p = dcf_judge.packet_run(store, row, on=DAY)
        assert not p.blocks
        exits = detail["outputs"]["exit"]
        assert set(exits) == {"bear", "base", "bull"}
        for case, horizons in exits.items():
            assert set(horizons) == {"5", "10"}
            for year, exit_ in horizons.items():
                assert json.loads(p.run_fields[f"run:exit:{case}:{year}"]) == exit_
                assert exit_["flows"][0] == pytest.approx(
                    [0, -342.59 / conversion * fresh[shares_key]]
                )
                assert previous["outputs"]["exit"][case][year]["flows"][0][1] == pytest.approx(
                    -348.11 / conversion * fresh[shares_key]
                )
                assert (
                    exit_["irr"] is not None and exit_["moic"] > 0 and exit_["implied_exit_pe"] > 0
                )
        assert exits["bear"]["10"]["exit_equity_m"] < exits["base"]["10"]["exit_equity_m"]
        assert exits["base"]["10"]["exit_equity_m"] < exits["bull"]["10"]["exit_equity_m"]
        if engine == "fcff":
            assert [exits[c]["5"]["exit_multiple"] for c in ("bear", "base", "bull")] == [
                12,
                14,
                16,
            ]

        partial = dict(exits["base"]["10"])
        partial.pop("implied_exit_pe")
        detail["outputs"]["exit"] = {"base": {"10": partial}}
        legacy = cast(sqlite3.Row, {**dict(row), "detail_json": json.dumps(detail)})
        packet = dcf_judge.packet_run(store, legacy, on=DAY)
        for year in ("5", "10"):
            assert json.loads(packet.run_fields[f"run:exit:base:{year}"]) == exits["base"][year]
        assert "run:exit:bear:5" not in packet.run_fields


def test_author_family_and_unversioned_judge_are_refused(own: KernelStore) -> None:
    with pytest.raises(ValueError, match="shares a model family"):
        dcf_judge.grade_run(own, "NOW", "claude-opus-5-6", _never, on=DAY)
    with pytest.raises(ValueError, match="not a full model ID"):
        dcf_judge.grade_run(own, "NOW", "opus", _never, on=DAY)
    # Same-family override produces review_note (never cleared) and refuses accept_p1
    note = dcf_judge.grade_run(
        own, "NOW", "claude-opus-5-6", _Judge(_reply()), on=DAY, allow_same_family=True
    )
    assert note["result"] == "review_note"
    assert not dcf_judge.is_cleared(own, "NOW")


def test_unknown_author_is_flagged_and_lineage_author_cannot_judge(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "NOW")
    kit.evidence(store, "NOW")
    _saved(store, source={})
    got = _grade(store, _reply())
    assert got["result"] == "cleared" and got["author_known"] is False
    assert dcf_judge.NO_AUTHOR in got["reason"]

    # Author from earlier run propagates through price refresh lineage
    _saved(store, source={"assumption_pass": {"model": f"anthropic/{WRITER}-20260101"}})
    _new_price(store)
    with pytest.raises(ValueError, match="shares a model family"):
        dcf_judge.grade_run(store, "NOW", "claude-opus-5-6", _never, on=DAY)


def test_new_assumption_pass_supersedes_earlier_family_author(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "NOW")
    kit.evidence(store, "NOW")
    old = _saved(store, source={"assumption_pass": {"model": "gemini-4-neon-high"}})
    new = _saved(
        store,
        source={
            "from_run": f"[s:{old['id']}]",
            "assumption_pass": {"model": "claude-opus-5-6"},
        },
    )
    assert dcf_judge.authors(store, new) == ["claude-opus-5-6"]
    # Gemini Neon can independently grade the new Opus-authored run (cross-family)
    got = dcf_judge.grade_run(store, "NOW", "gemini-4-neon-high", _Judge(_reply()), on=DAY)
    assert got["result"] == "cleared" and got["judge_independence"] == "cross_family"
    # While Claude still cannot grade its own run
    with pytest.raises(ValueError, match="shares a model family"):
        dcf_judge.grade_run(store, "NOW", "claude-opus-5-6", _never, on=DAY)
    store.close()


def test_false_quote_retries_once_then_holds_and_failed_call_holds(own: KernelStore) -> None:
    row = dcf.latest(own, "NOW")
    assert row is not None
    p = dcf_judge.packet_run(own, row, on=DAY)
    bad = _p1(p) | {"quote": "nonexistent text"}
    judge = _Judge(_reply(bad), _reply())
    got = dcf_judge.grade_run(own, "NOW", JUDGE, judge, on=DAY)
    assert got["result"] == "cleared" and len(judge.asked) == 2 and got["retried"]

    hold = _grade(own, _reply(bad), _reply(bad))
    assert hold["result"] == "hold" and hold["reason_code"] == "judge_degraded"

    recovered = _grade(own, llm.LLMError("timeout"), _reply())
    assert recovered["result"] == "cleared" and recovered["retried"] == ["timeout"]

    failed = _grade(own, llm.LLMError("timeout"), llm.LLMError("timeout"))
    assert (
        failed["result"] == "hold"
        and failed["reason_code"] == "judge_failed"
        and failed["retried"] == ["timeout"]
    )


def test_packet_too_long_or_not_blind_holds_without_calling(
    own: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dcf_judge, "PACKET_CHARS", 10)
    got = dcf_judge.grade_run(own, "NOW", JUDGE, _never, on=DAY)
    assert got["result"] == "hold" and got["reason_code"] == "packet_too_long"
    monkeypatch.undo()

    # Model name leaked into assumption prose triggers packet_not_blind hold
    dcf.save(
        own,
        "NOW",
        "driver:acv",
        INPUTS,
        on=DAY,
        source={"assumption_pass": {"model": WRITER, "reasoning": f"Written by {WRITER}."}},
    )
    own.commit()
    got2 = dcf_judge.grade_run(own, "NOW", JUDGE, _never, on=DAY)
    assert got2["result"] == "hold" and got2["reason_code"] == "packet_not_blind"


def test_only_scores_findings_and_blocks_decide_and_p1_acceptance(own: KernelStore) -> None:
    row = dcf.latest(own, "NOW")
    assert row is not None
    p1 = _p1(dcf_judge.packet_run(own, row, on=DAY))
    got = _grade(own, _reply(p1, p1 | {"severity": "P0"}))
    assert got["result"] == "not_cleared"
    with pytest.raises(dcf.DcfError, match="P0 can never be accepted"):
        dcf_judge.accept_p1(own, "NOW", 2, "Trying to waive P0", on=DAY)

    # Single P1 -> accepting it clears the grade
    _grade(own, _reply(p1))
    assert not dcf_judge.is_cleared(own, "NOW")
    accepted = dcf_judge.accept_p1(own, "NOW", 1, "Cash footnote reviewed", on=DAY)
    assert accepted["result"] == "cleared" and dcf_judge.is_cleared(own, "NOW")
    with pytest.raises(dcf.DcfError, match="already accepted"):
        dcf_judge.accept_p1(own, "NOW", 1, "Again", on=DAY)


def test_price_refresh_keeps_grade_while_lever_or_layout_bump_ends_it(
    own: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert dcf_judge.standing(own, "NOW") is None
    _grade(own, _reply())
    assert (_standing(own).valid, _standing(own).words) == (True, f"judged on {DAY}")
    _new_price(own)
    assert _standing(own).valid and _standing(own).words == f"judged on {DAY}, price updated"

    monkeypatch.setattr(dcf_judge, "LAYOUT_VERSION", dcf_judge.LAYOUT_VERSION + 1)
    assert not _standing(own).valid and "layout or notes" in _standing(own).words
    monkeypatch.undo()
    assert _standing(own).valid

    _lever(own)
    assert not _standing(own).valid and "the model changed" in _standing(own).words
    with pytest.raises(dcf.DcfError, match="no grade in force"):
        dcf_judge.accept_p1(own, "NOW", 1, "Known", on=DAY)


def test_reader_hub_and_trust_show_grade_and_hold_preserves_earlier(
    own: KernelStore, tmp_path: Path
) -> None:
    row = dcf.latest(own, "NOW")
    assert row is not None
    p1 = _p1(dcf_judge.packet_run(own, row, on=DAY))
    assert "No independent grade is stored" in reader.dcf_panel(own, "NOW")

    _grade(own, _reply(p1, p1 | {"severity": "P2", "defect": "Minor wording."}))
    panel = reader.dcf_panel(own, "NOW")
    assert "Not cleared" in panel and p1["defect"] in panel and "Minor wording." not in panel

    _grade(own, llm.LLMError("timeout"), llm.LLMError("timeout"))
    head = reader_v4.dcf_summary(own, own.issuer_id("NOW") or 0, "NOW")
    assert "Grade: on hold (earlier grade: not cleared)" in head and "k-pill-bad" in head

    _grade(own, _reply())
    _grade(own, llm.LLMError("timeout"), llm.LLMError("timeout"))
    held = _standing(own)
    assert held.result == "hold" and held.earlier is not None and held.earlier.result == "cleared"
    head2 = reader_v4.dcf_summary(own, own.issuer_id("NOW") or 0, "NOW")
    assert "Grade: on hold (earlier grade: cleared)" in head2 and "k-pill-warn" in head2
    waiting = {"trades": 0, "challenges": 0, "alerts": 0}
    titles = [i.title for i in reader_v4.issues(own, tmp_path, waiting)]
    assert "1 DCF workbook did not pass the independent check" in titles


def test_cli_eval_dcf_and_accept_p1(
    own: KernelStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    row = dcf.latest(own, "NOW")
    assert row is not None
    p1 = _p1(dcf_judge.packet_run(own, row, on=DAY))
    db = tmp_path / "k.db"

    def _open(_now: object) -> bool:
        return False

    def _closed(_now: object) -> bool:
        return True

    def _pick_judge(_wrote: object, pinned: str | None = None) -> modeleval.Judge:
        del pinned
        return modeleval.Judge(JUDGE, "gemini", modeleval.CROSS)

    def _fake_recorded(
        _store: KernelStore, _purpose: str
    ) -> Callable[[str, str, str], llm.Completion]:
        def _complete(_prompt: str, model: str, _ticker: str) -> llm.Completion:
            return llm.Completion(text=_reply(p1), model=model)

        return _complete

    monkeypatch.setattr(loop, "protected", _open)
    monkeypatch.setattr(modeleval, "judge_model_for", _pick_judge)
    monkeypatch.setattr(lens_cli, "recorded", _fake_recorded)
    code = cli.main(["eval", "dcf", "--ticker", "NOW", "--db", str(db)])
    assert code == 1  # not_cleared
    assert '"not_cleared"' in capsys.readouterr().out

    # Accepting P1 works even during protected window and returns 0
    monkeypatch.setattr(loop, "protected", _closed)
    code2 = cli.main(
        ["eval", "dcf", "--ticker", "NOW", "--db", str(db), "--accept-p1", "1", "--reason", "Ok"]
    )
    assert code2 == 0
    assert '"cleared"' in capsys.readouterr().out


def test_public_boundary_and_rubric_dimensions() -> None:
    tree = runpy.run_path(str(ROOT / "execution/verify_public_tree.py"))
    content = cast(Callable[[str, bytes], set[str]], tree["content_violation_categories"])
    named = cast(Callable[[str], str | None], tree["forbidden_path_category"])
    files = (
        "src/kernel/dcf_judge.py",
        "src/kernel/dcf_view_check.py",
        "src/kernel/evals/rubrics/dcf_workbook.md",
        "src/kernel/evals/rubrics/dcf_presentation.md",
        "src/kernel/skills/dcf-judge/SKILL.md",
        "src/kernel/tests/test_dcf_judge.py",
    )
    for name in files:
        assert named(name) is None and content(name, (ROOT / name).read_bytes()) == set(), name
    expected = (
        "driver_and_operating_trajectory terminal_value_and_lifecycle_returns "
        "scenario_asymmetry_and_risk_calibration peer_and_market_triangulation"
    )
    assert THRESHOLD == 0.85
    assert sum(WEIGHTS.values()) == pytest.approx(1.0)
    assert " ".join(DIMENSIONS) == expected
    skill = loop.skill("dcf-judge")
    for name in (*DIMENSIONS, *dcf_judge.QUESTIONS):
        assert f'"{name}"' in skill


def test_grade_run_fails_fast_on_gate_blocks_without_calling_llm(
    own: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kernel import dcf_check

    blocked = dcf_check.Report((dcf_check.Finding("M3", "block", ("run:history",), "mismatch"),))

    def fake_blocked(*_a: object, **_kw: object) -> dcf_check.Report:
        return blocked

    monkeypatch.setattr(dcf_check, "check_run", fake_blocked)
    got = dcf_judge.grade_run(own, "NOW", JUDGE, _never, on=DAY, gate=True)
    assert got["result"] == "not_cleared"
    assert got["reason_code"] == "gate_blocked"
    assert got["blocks"] == ["block M3: mismatch (run:history)"]


def test_packet_run_excludes_w3_stale_brief_flag_from_judge(
    own: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kernel import dcf_check

    row = dcf.latest(own, "NOW")
    assert row is not None
    rep = dcf_check.Report(
        (
            dcf_check.Finding("W3", "flag", ("artifact:1",), "stale brief"),
            dcf_check.Finding("W1", "flag", ("run:history",), "implied q4 missing"),
        )
    )

    def fake_flags(*_a: object, **_kw: object) -> dcf_check.Report:
        return rep

    monkeypatch.setattr(dcf_check, "check_run", fake_flags)
    pkt = dcf_judge.packet_run(own, row, on=DAY, gate=True)
    assert "stale brief" not in pkt.text
    assert "implied q4 missing" in pkt.text


def test_verified_ref_line_cell_is_accepted_and_review_reasons_emitted(own: KernelStore) -> None:
    dcf.save(
        own,
        "NOW",
        "driver:acv",
        INPUTS,
        on=DAY,
        source={
            "assumption_pass": {
                "model": WRITER,
                "review_reasons": {
                    "fade_check": "Exit multiple reflects recurring SaaS durability."
                },
                "diagnostics": {"base_value_per_share": 42.5},
            }
        },
    )
    own.commit()
    row = dcf.latest(own, "NOW")
    assert row is not None
    p = dcf_judge.packet_run(own, row, on=DAY)
    assert "run:assumption:review_reasons" in p.run_fields
    assert "run:assumption:diagnostics" in p.run_fields
    ref = next(k for k in p.ref_lines if k.startswith("[e:"))
    finding = {
        "cell": ref,
        "quote": p.ref_lines[ref][:20],
        "evidence": ["run:outputs:value_per_share"],
        "severity": "P2",
        "dimension": "peer_and_market_triangulation",
        "defect": "Context note checked.",
        "effect": "Informational.",
    }
    got = _grade(own, _reply(finding))
    assert got["result"] == "cleared" and got["retried"] == []
    bad = finding | {"quote": "definitely not present in ref line"}
    hold = _grade(own, _reply(bad), _reply(bad))
    assert hold["result"] == "hold" and hold["reason_code"] == "judge_degraded"

    # Tautological cell == evidence when cell is a ref_line must be rejected!
    tautology = finding | {"evidence": [ref]}
    hold_taut = _grade(own, _reply(tautology), _reply(tautology))
    assert hold_taut["result"] == "hold" and hold_taut["reason_code"] == "judge_degraded"
    assert any("evidence for itself" in f for f in hold_taut["retried"])


def test_packet_shows_the_computed_facts_summary_in_one_compact_cell(own: KernelStore) -> None:
    row = dcf.latest(own, "NOW")
    assert row is not None
    assert "run:assumption:facts_summary" not in dcf_judge.packet_run(own, row, on=DAY).run_fields
    summary = dcf_assume.build_factual_summary(
        {
            **dcf.run("driver:acv", INPUTS),
            "live_price": 35.237,
            "diagnostics": {
                "largest_judgments_per_share": [
                    {"rank": 1, "label": "Expansion", "effect_per_share": 4.123456}
                ]
            },
        },
        prior_run=row,
    )
    row = _saved(own, source={"assumption_pass": {"model": WRITER, "facts_summary": summary}})
    p = dcf_judge.packet_run(own, row, on=DAY)
    cell = p.run_fields["run:assumption:facts_summary"]
    assert f"run:assumption:facts_summary: {cell}" in p.text.splitlines()
    shown = json.loads(cell)
    assert shown["headline"] == {k: round(v, 4) for k, v in summary["headline"].items()}
    assert shown["ranked_sensitivities"] == [[1, "Expansion", 4.1235]]
    for case in ("bear", "base", "bull"):
        check, floor = summary["cross_check"][case], summary["cash_floors"][case]
        assert shown["cross_check"][case]["value_per_share"] == round(check["value_per_share"], 4)
        assert shown["cash_floors"][case] == floor | {"cash_m": round(floor["cash_m"], 4)}
    assert shown["prior_bridge"]["run_id"] == summary["prior_bridge"]["run_id"]


def test_authors_unions_audit_passes_and_breaks_inside_inputs_from(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "NOW")
    kit.evidence(store, "NOW")
    # Latest pass used Gemini on pass1 and fell back to Claude on repair; older inputs_from
    # holds a superseded pass from another model that must NOT leak in.
    row = _saved(
        store,
        source={
            "assumption_pass": {
                "model": "gemini-4-neon-high",
                "audit": {
                    "passes": {
                        "pass1": {"model": "gemini-4-neon-high"},
                        "pass2": {"model": "gemini-4-neon-high"},
                        "repair": {"model": "claude-opus-5-6"},
                    }
                },
            },
            "inputs_from": {
                "assumption_pass": {"model": "gpt-5-2"},
            },
        },
    )
    got_authors = dcf_judge.authors(store, row)
    assert got_authors == ["gemini-4-neon-high", "claude-opus-5-6"]
    assert "gpt-5-2" not in got_authors
    # Both Gemini and Claude are blocked from independently grading a mixed-pass run
    with pytest.raises(ValueError, match="shares a model family"):
        dcf_judge.grade_run(store, "NOW", "claude-opus-5-6", _never, on=DAY)
    with pytest.raises(ValueError, match="shares a model family"):
        dcf_judge.grade_run(store, "NOW", "gemini-4-neon-high", _never, on=DAY)
    store.close()


def test_grade_run_accepts_completion_and_emits_source_reasons_and_missing_facts(
    own: KernelStore,
) -> None:
    dcf.save(
        own,
        "NOW",
        "driver:acv",
        INPUTS,
        on=DAY,
        source={
            "reasons": {
                "strategic_investments_m": "Carried from FY25 10-K note 6 by gemini-4-neon-high."
            },
            "missing_facts": ["ytd:operating_cash_flow_m"],
            "assumption_pass": {"model": WRITER},
        },
    )
    own.commit()
    row = dcf.latest(own, "NOW")
    assert row is not None
    p = dcf_judge.packet_run(own, row, on=DAY)
    assert "run:source:reasons" in p.run_fields
    assert "run:source:missing_facts" in p.run_fields
    assert "gemini-4-neon-high" not in p.run_fields["run:source:reasons"]

    # Completion preserves answered_model & fallback_from
    res = dcf_judge.grade_run(
        own,
        "NOW",
        JUDGE,
        lambda _p: llm.Completion(_reply(), "gemini-9-fallback-high", fallback_from=JUDGE),
        on=DAY,
    )
    assert res["result"] == "cleared"
    assert res["judge_model"] == "gemini-9-fallback-high"
    assert res["judge_fallback_from"] == JUDGE

    # Fallback into author's family downgrades to review_note (never cleared!)
    downgraded = dcf_judge.grade_run(
        own,
        "NOW",
        JUDGE,
        lambda _p: llm.Completion(_reply(), "claude-opus-5-6", fallback_from=JUDGE),
        on=DAY,
    )
    assert downgraded["result"] == "review_note"
    assert downgraded["reason_code"] == "same_family_override"

    # Non-0.25-increment score is rejected
    bad_score = _grade(
        own,
        _reply(scores={"driver_and_operating_trajectory": 0.99}),
        _reply(scores={"driver_and_operating_trajectory": 0.99}),
    )
    assert bad_score["result"] == "hold" and bad_score["reason_code"] == "judge_degraded"

    # A deferrable quota pause queues cleanly without clobbering an existing cleared grade
    # or overwriting the DCF series run_id.
    assert _grade(own, _reply())["result"] == "cleared"
    assert dcf_judge.is_cleared(own, "NOW")
    run_id = int(row["id"])
    queued = _grade(own, llm.LLMError("quota", model=JUDGE, transport=llm.AGY_TRANSPORT))
    assert queued["status"] == "queued" and queued["result"] == "hold"
    assert queued["run_id"] == run_id and isinstance(queued["id"], int)
    assert dcf_judge.is_cleared(own, "NOW")

    # P1-2: review_note and transient hold never revoke an independent cleared grade in is_run_cleared
    assert dcf_judge.is_run_cleared(own, "NOW", run_id)
    review_note = dcf_judge.grade_run(
        own, "NOW", "claude-opus-5-6", _Judge(_reply()), on=DAY, allow_same_family=True
    )
    assert review_note["result"] == "review_note"
    assert dcf_judge.is_run_cleared(own, "NOW", run_id)
    transient_hold = _grade(own, llm.LLMError("timeout"), llm.LLMError("timeout"))
    assert transient_hold["result"] == "hold"
    assert dcf_judge.is_run_cleared(own, "NOW", run_id)
    # A controlling independent not_cleared DOES revoke is_run_cleared
    p1 = _p1(dcf_judge.packet_run(own, row, on=DAY))
    failed_indep = _grade(own, _reply(p1))
    assert failed_indep["result"] == "not_cleared"
    assert not dcf_judge.is_run_cleared(own, "NOW", run_id)


def test_product_names_in_cited_passage_do_not_trigger_packet_not_blind(own: KernelStore) -> None:
    # P1-1: Cited company transcript mentioning AI products ("Gemini 3 Pro", "GPT-5") must NOT
    # permanently hold a DCF whose judge/author are unrelated models.
    own.begin()
    doc_id = own.insert_one(
        "documents",
        {"issuer_id": own.issuer_id("NOW"), "kind": "earnings_call", "source": "ir"},
    )
    passage_id = own.insert_one(
        "passages",
        {
            "document_id": doc_id,
            "kind": "turn",
            "speaker": "CEO",
            "locator_json": "{}",
            "text": "Enterprise customers adopted Gemini 3 Pro and GPT-5 integrations this quarter.",
        },
    )
    own.commit()
    dcf.save(
        own,
        "NOW",
        "driver:acv",
        INPUTS,
        on=DAY,
        source={
            "missing_facts": {"Segment margins": "Not disclosed in filing."},
            "price_cite": "[s:1]",
            "assumption_pass": {
                "model": WRITER,
                "prose": {"reasoning": f"AI demand supported by call commentary [p:{passage_id}]."},
            },
        },
    )
    own.commit()
    row = dcf.latest(own, "NOW")
    assert row is not None
    pkt = dcf_judge.packet_run(own, row, on=DAY)
    assert "run:source:missing_facts:Segment margins" in pkt.run_fields
    assert "run:source:price_cite" in pkt.run_fields
    assert "Gemini 3 Pro" in pkt.text and "GPT-5" in pkt.text
    got = _grade(own, _reply())
    assert got["result"] == "cleared"
