"""The blind judge of a DCF workbook: what it sees, how code proves its reply, and the result.

Each reply is written here; no test calls a model.
"""

from __future__ import annotations

import datetime as dt
import json
import runpy
import sqlite3
import types
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from kernel import __main__ as cli
from kernel import (
    commitments,
    dcf,
    dcf_check,
    dcf_drivers,
    dcf_judge,
    dcf_readiness,
    dcf_sheets,
    dcf_workbook,
    lens_cli,
    llm,
    loop,
    modeleval,
    reader,
    reader_v4,
)
from kernel.dcf_book import a1
from kernel.dcf_reading import Reading, is_formula, is_number
from kernel.store import KernelStore
from kernel.tests import dcf_judge_cases as cases
from kernel.tests import dcf_sheet_kit as kit

ROOT = Path(__file__).resolve().parents[3]
DAY = cases.DAY
JUDGE = "claude-judge-9"
WRITER = "claude-writer-7"
BUILD_LOG = "The first draft failed the gate and a second pass repaired it"
TEXT, DIMENSIONS = dcf_judge.rubric()
P1: dict[str, Any] = {
    "cell": "Valuation!L16",
    "quote": "operating leases out",
    "evidence": ["Valuation!B16"],
    "severity": "P1",
    "dimension": "honesty",
    "defect": "The note does not give the lease cost.",
    "effect": "The owner cannot size it.",
}
Sample = tuple[KernelStore, sqlite3.Row, Path]


def _reply(*findings: dict[str, Any], scores: Any = None, **more: Any) -> str:
    held: dict[str, Any] = {**dict.fromkeys(DIMENSIONS, 4.5), **(scores or {})}
    questions = dict.fromkeys(dcf_judge.QUESTIONS, "Answered.")
    return json.dumps({"scores": held, "questions": questions, "findings": findings} | more)


class _Judge:
    """Gives its replies in order and keeps what it was asked."""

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


def _saved(store: KernelStore) -> sqlite3.Row:
    source = {"note": BUILD_LOG, "assumption_pass": {"model": WRITER, "log": BUILD_LOG}}
    return kit.saved(store, "NOW", "driver:acv", cases.INPUTS, source=source)


@pytest.fixture(scope="module")
def sample(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Sample]:
    """A run whose assumptions a model wrote, and its workbook. Tests only read it."""
    folder = tmp_path_factory.mktemp("judge")
    store = kit.store_for(folder, "NOW")
    cases.evidence(store)
    row = _saved(store)
    path = folder / "now.xlsx"
    path.write_bytes(dcf_workbook.build(row, store, DAY).content)
    yield store, row, path
    store.close()


@pytest.fixture(scope="module")
def seen(sample: Sample) -> dcf_judge.Packet:
    store, row, path = sample
    return dcf_judge.packet(store, row, path, on=DAY)


@pytest.fixture
def own(tmp_path: Path) -> Iterator[KernelStore]:
    """A store that a test can write to."""
    store = kit.store_for(tmp_path, "NOW")
    cases.evidence(store)
    _saved(store)
    yield store
    store.close()


def _grade(store: KernelStore, *replies: str | Exception, **more: Any) -> dict[str, Any]:
    return dcf_judge.grade(store, "NOW", JUDGE, _Judge(*replies), on=DAY, **more)


# --- 1. blindness ------------------------------------------------------------------------------


def test_the_packet_holds_no_author_no_build_log_and_no_earlier_grade(own: KernelStore) -> None:
    said = "The judge of yesterday called the lease note weak"
    first = _grade(own, _reply(P1 | {"defect": said}, scores={"peers": 2.5}))
    assert first["author_models"] == [WRITER] and first["result"] == "not_cleared"

    asked = _Judge(_reply())
    dcf_judge.grade(own, "NOW", JUDGE, asked, on=DAY)
    (prompt,) = asked.asked
    packet = prompt[prompt.index("# Packet") :]
    for hidden in (WRITER, JUDGE, BUILD_LOG, said, "assumption_pass", dcf_judge.JOB, "not_cleared"):
        assert hidden not in packet
    assert "2.5" not in packet[packet.index("## Peers") :]


def test_the_packet_shows_raw_cells_sources_and_what_the_workbook_leaves_out(
    sample: Sample, seen: dcf_judge.Packet
) -> None:
    text, read = seen.text, Reading(sample[2])
    for (tab, row, col), typed in read.typed.items():  # nothing is cut
        assert f"\n{a1(row, col)} " in text[text.index(f"### Tab {tab}") :], (tab, a1(row, col))
        if is_formula(typed):
            assert typed in text
    assert '[f:68] {"metric": "revenue"' in text or "[f:68] {" in text
    assert "MNDY has a row in Valuation" in text and "flag R2" in text
    assert not seen.unresolved and not seen.blocks
    cited = {f"[{k}:{n}]" for _, held in dcf_judge._claims(read) for k, n in held}  # pyright: ignore[reportPrivateUsage]
    assert cited <= seen.refs


def test_a_long_guidance_quote_is_cut_around_its_figure() -> None:
    around = dcf_judge._around  # pyright: ignore[reportPrivateUsage]
    short = "We expect  an operating margin of 31%\nfor the year"
    assert around(short, (0.31,), "guidance:operating_margin") == " ".join(short.split())
    filler = "We are proud of the team and of our customers in 40 countries. " * 40
    said = "For the year we raise subscription revenue to a range of $12,835 million to $12,845"
    cut = around(
        f"{filler}{said} million. {filler}", (12_835e6, 12_845e6), "x:subscription_revenue"
    )
    assert said in cut and cut.startswith("... ") and cut.endswith(" ...")
    assert len(cut) <= dcf_judge.QUOTE_CHARS + 8
    # Without the figure in it, the part that is about the measure stays.
    cut = around(f"{filler}The operating margin rises. {filler}", (0.5,), "x:operating_margin")
    assert "operating margin rises" in cut


def test_old_guidance_with_long_quotes_does_not_fill_the_packet(own: KernelStore) -> None:
    """Every statement stays in the packet with its figure and cite; only its quote is cut."""
    row = dcf.latest(own, "NOW")
    assert row is not None
    path = Path(own.path).with_name("now.xlsx")
    path.write_bytes(dcf_workbook.build(row, own, DAY).content)
    before = dcf_judge.packet(own, row, path, on=DAY)
    issuer = own.issuer_id("NOW")
    turn = "We thank our customers and our partners for this quarter. " * 60
    claims = [
        types.SimpleNamespace(
            fact_id=9_000 + n, metric_key="claim:revenue", made="2026-02-01", target="2026-12-31",
            span="year", comparator="eq", low=1.0e9 + n, high=None, unit="USD", speaker="CFO",
            quote=f"{turn}We expect revenue of {1.0e9 + n:.0f}. {turn}",
        )
        for n in range(60)
    ]  # fmt: skip
    assert issuer is not None and sum(len(c.quote) for c in claims) > 400_000
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(commitments, "claims", MagicMock(return_value=claims))
        after = dcf_judge.packet(own, row, path, on=DAY)
    assert {f"[f:{c.fact_id}]" for c in claims} <= after.refs and before.refs <= after.refs
    assert all(f"We expect revenue of {c.low:.0f}" in after.text for c in claims)
    assert len(after.text) - len(before.text) < 60 * (dcf_judge.QUOTE_CHARS + 300)


def test_a_row_shows_only_what_differs_from_the_usual_and_how_it_was_measured(
    seen: dcf_judge.Packet, own: KernelStore
) -> None:
    rows = dcf_judge._Rows(own, "NOW", ())  # pyright: ignore[reportPrivateUsage]
    fact = next(r for r in own.facts_by_id(range(1, 60)) if r["kind"] == "reported")
    held = rows.fact(fact)
    assert held is not None and not {"ticker", "status", "kind", "scale"} & held.keys()
    assert held["metric"] == fact["metric_key"] and held["value"] == fact["value"]
    assert fact["period_end"] in held["period"] and dcf_judge.FACT_ROWS in seen.text
    odd = rows.fact(cast(Any, dict(fact) | {"status": "held", "kind": "derived", "scale": "m"}))
    assert odd is not None and (odd["status"], odd["kind"], odd["scale"]) == (
        "held",
        "derived",
        "m",
    )
    detail = {"low": 28.66, "high": 96.15, "low_on": "2022-09-30", "used": ["CRM"], "missing": []}
    base = {"ticker": "NOW", "kind": "valuation", "observed_on": DAY, "value": 0.1, "unit": "ratio"}
    base |= {"series_key": "valuation:NOW:trailing_pe_percentile", "currency": None}
    base |= {"publisher": "test", "captured_at": f"{DAY}T00:00:00+00:00", "supersedes_id": None}
    (number,) = own.add_series([base | {"detail_json": json.dumps(detail)}])
    shown = rows.observed(own.series_by_id([number])[0])
    assert shown is not None and (shown["low"], shown["low_on"]) == (28.66, "2022-09-30")
    assert shown["used"] == ["CRM"] and "missing" not in shown


def test_a_packet_that_is_too_long_or_names_a_model_is_a_hold_without_a_call(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, own: KernelStore
) -> None:
    monkeypatch.setattr(dcf_judge, "PACKET_CHARS", 1000)
    held = dcf_judge.grade(own, "NOW", JUDGE, _never, on=DAY)
    assert (held["result"], held["reason_code"]) == ("hold", "packet_too_long")
    monkeypatch.undo()

    def note(book: Any) -> None:
        book["Valuation"]["L16"] = f"Written by {WRITER}"

    path = sample[2].with_name("named.xlsx")
    path.write_bytes(kit.changed(sample[2].read_bytes(), work=note))
    held = dcf_judge.grade(own, "NOW", JUDGE, _never, on=DAY, path=path)
    assert (held["result"], held["reason_code"]) == ("hold", "packet_not_blind")


# --- 2. independence ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [WRITER, WRITER.upper(), f"{WRITER}[1m]", f"{WRITER}-20260101", f"anthropic/{WRITER}"],
)
def test_the_author_cannot_judge(own: KernelStore, name: str) -> None:
    with pytest.raises(ValueError, match="cannot judge the workbook"):
        dcf_judge.grade(own, "NOW", name, _never, on=DAY)
    assert not own.runs(dcf_judge.JOB)


@pytest.mark.parametrize(
    "name", ["opus", "Sonnet", "fable", "haiku[1m]", "claude-opus", "gemini", ""]
)
def test_a_judge_without_its_version_is_refused(own: KernelStore, name: str) -> None:
    """An alias can mean the author, so code cannot prove that it does not."""
    with pytest.raises(ValueError, match="not a full model ID"):
        dcf_judge.grade(own, "NOW", name, _never, on=DAY)
    assert not own.runs(dcf_judge.JOB)


def _by(store: KernelStore, model: str | None) -> None:
    """A run whose stored author is ``model``, or that has no stored author."""
    source = {"assumption_pass": {"model": model}} if model else {}
    kit.saved(store, "NOW", "driver:acv", cases.INPUTS, source=source, on="2026-11-22")


def test_a_provider_in_a_name_hides_no_author(own: KernelStore) -> None:
    _by(own, "claude-opus-5-6")
    with pytest.raises(ValueError, match="cannot judge the workbook"):
        dcf_judge.grade(own, "NOW", "anthropic/claude-opus-5-6", _never, on=DAY)
    _by(own, "google/gemini-4-neon")
    with pytest.raises(ValueError, match="cannot judge the workbook"):
        dcf_judge.grade(own, "NOW", "gemini-4-neon", _never, on=DAY)
    asked = _Judge(_reply())
    held = dcf_judge.grade(own, "NOW", "anthropic/claude-opus-5-6", asked, on=DAY)
    assert held["result"] == "cleared" and held["author_known"] is True


def test_a_grade_says_when_no_author_is_stored(own: KernelStore, tmp_path: Path) -> None:
    """Nothing proves then that the judge did not write the assumptions."""

    def told() -> None:
        page = reader.dcf_panel(own, "NOW")
        assert dcf_judge.NO_AUTHOR in page and "every condition is met" not in page
        assert dcf_judge.NO_AUTHOR in _standing(own).words

    _by(own, None)
    held = _grade(own, _reply())
    assert held["result"] == "cleared" and held["author_models"] == []
    assert held["author_known"] is False and dcf_judge.NO_AUTHOR in held["reason"]
    told()
    issuer = own.issuer_id("NOW") or 0
    assert "Grade: cleared, author not recorded" in reader_v4.dcf_summary(own, issuer, "NOW")
    waiting = {"trades": 0, "challenges": 0, "alerts": 0}
    titles = [i.title for i in reader_v4.issues(own, tmp_path, waiting)]
    assert "1 DCF workbook passed a check that may not be independent" in titles
    assert "1 DCF workbook did not pass the independent check" not in titles

    assert dcf_judge.NO_AUTHOR in _grade(own, _reply(P1))["reason"]
    told()
    done = dcf_judge.accept_p1(own, "NOW", 1, "Known to me", on=DAY)  # it stays after that
    assert done["result"] == "cleared" and dcf_judge.NO_AUTHOR in done["reason"]
    told()


def test_the_author_of_an_earlier_run_cannot_judge_a_run_made_from_it(own: KernelStore) -> None:
    _new_price(own)
    latest = dcf.latest(own, "NOW")
    assert latest is not None and dcf_judge.authors(own, latest) == [WRITER]
    with pytest.raises(ValueError, match="cannot judge the workbook"):
        dcf_judge.grade(own, "NOW", WRITER, _never, on=DAY)


# --- 3. the protected windows ------------------------------------------------------------------


class _Clock(dt.datetime):
    at = dt.datetime(2026, 11, 21, 12)

    @classmethod
    def now(cls, tz: Any = None) -> Any:
        return cls.at


def _cli(folder: Path, *more: str) -> int:
    return cli.main(["eval", "dcf", "--db", str(folder / "k.db"), "--ticker", "NOW", *more])


@pytest.mark.parametrize(
    ("at", "blocked"),
    [
        (dt.datetime(2026, 11, 21, 3, 54), False),
        (dt.datetime(2026, 11, 21, 3, 55), True),
        (dt.datetime(2026, 11, 21, 5, 4), True),
        (dt.datetime(2026, 11, 21, 5, 5), False),
        (dt.datetime(2026, 12, 1, 19, 54), False),
        (dt.datetime(2026, 12, 1, 19, 55), True),
        (dt.datetime(2026, 12, 1, 23, 34), True),
        (dt.datetime(2026, 12, 1, 23, 35), False),
        (dt.datetime(2026, 12, 2, 20, 0), False),
    ],
)
@pytest.mark.usefixtures("own")
def test_both_protected_windows_stop_the_verb(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    at: dt.datetime,
    blocked: bool,
) -> None:
    called: list[str] = []

    def grade(store: KernelStore, ticker: str, judge: str, ask: Any, **more: Any) -> dict[str, Any]:
        called.append(judge)
        return {"result": "cleared"}

    monkeypatch.setattr(dcf_judge, "grade", grade)
    monkeypatch.setattr(_Clock, "at", at)
    monkeypatch.setattr(lens_cli.dt, "datetime", _Clock)
    code = _cli(tmp_path)
    monkeypatch.undo()
    default = modeleval.judge_model_for([llm.MODEL]).model
    assert (code, called) == ((4, []) if blocked else (0, [default]))
    assert ("protected LLM window" in capsys.readouterr().err) is blocked


def test_the_command_judges_the_latest_run_and_records_its_call(
    own: KernelStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    replies = [_reply(), _reply(P1), llm.LLMError("timeout")]
    models: list[str] = []

    def complete(prompt: str, *, model: str) -> llm.Completion:
        models.append(model)
        reply = replies.pop(0)
        if isinstance(reply, llm.LLMError):
            raise reply
        return llm.Completion(text=reply, model=model)

    monkeypatch.setattr(llm, "complete", complete)
    monkeypatch.setattr(llm, "agy_complete", complete)  # the default judge is a Gemini model
    monkeypatch.setattr(loop, "protected", lambda now: False)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    assert [_cli(tmp_path), _cli(tmp_path, "--judge", JUDGE), _cli(tmp_path)] == [0, 1, 1]
    default = modeleval.judge_model_for([llm.MODEL]).model
    assert models == [default, JUDGE, default]
    results = [json.loads(r["detail_json"])["result"] for r in own.runs(dcf_judge.JOB)]
    assert results == ["cleared", "not_cleared", "hold"]
    assert len(own.runs("llm_call")) == 3
    assert '"judge_failed"' in capsys.readouterr().out
    assert _cli(tmp_path, "--judge", WRITER) != 0 and len(models) == 3


# --- 4. a reply or packet that is not complete ---------------------------------------------------


def test_a_cite_without_a_stored_row_is_a_hold_without_a_call(
    own: KernelStore, sample: Sample, tmp_path: Path
) -> None:
    path = tmp_path / "cite.xlsx"
    typed = {("Valuation", "L16"): "Commercial paper in [f:99999]"}
    path.write_bytes(kit.changed(sample[2].read_bytes(), typed))
    held = dcf_judge.grade(own, "NOW", JUDGE, _never, on=DAY, path=path)
    assert (held["result"], held["reason_code"]) == ("hold", "unresolved_cite")
    assert "[f:99999]" in held["reason"] and held["scores"] == {}


def _without(name: str) -> str:
    held = json.loads(_reply())
    del held["scores"][name]
    return json.dumps(held)


@pytest.mark.parametrize(
    "bad",
    [
        "The workbook is excellent. Verdict: cleared.",
        "[]",
        _reply()[:-2],
        _without("peers"),
        _reply(scores={"peers": "5"}),
        _reply(scores={"peers": True}),
        _reply(scores={"peers": 5.5}),
        _reply(scores={"charm": 5}),
        _reply(questions={"largest_judgment": "Named."}),
        _reply(findings="none"),
        _reply(P1 | {"severity": "minor"}),
        _reply(P1 | {"dimension": "charm"}),
        _reply(P1 | {"evidence": []}),
        _reply(P1 | {"evidence": ["[f:99999]"]}),
        _reply(P1 | {"effect": " "}),
    ],
)
def test_a_reply_that_is_not_valid_twice_is_a_hold(sample: Sample, seen: Any, bad: str) -> None:
    held, faults = dcf_judge.parse(seen, bad, DIMENSIONS)
    assert not held and faults
    asked = _Judge(bad, bad)
    held, reason, _ = dcf_judge._judged(seen, asked, (JUDGE, WRITER), DIMENSIONS)  # pyright: ignore[reportPrivateUsage]
    assert not held and reason is not None and reason[0] == "judge_degraded"
    assert len(asked.asked) == 2


def test_a_failed_call_is_a_hold(own: KernelStore) -> None:
    held = _grade(own, llm.LLMError("timeout"))
    assert (held["result"], held["reason_code"]) == ("hold", "judge_failed")
    (row,) = own.runs(dcf_judge.JOB)
    assert row["status"] == "failed" and json.loads(row["detail_json"])["result"] == "hold"


# --- 5. every finding is proved against the file -------------------------------------------------


def test_a_false_quote_is_asked_again_once_and_then_a_hold(own: KernelStore) -> None:
    false = P1 | {"quote": "leases are in debt"}
    held = _grade(own, _reply(false), _reply(false))
    assert (held["result"], held["reason_code"]) == ("hold", "judge_degraded")
    assert held["findings"] == [] and held["scores"] == {}

    asked = _Judge(_reply(false), _reply(P1))
    held = dcf_judge.grade(own, "NOW", JUDGE, asked, on=DAY)
    assert "which Valuation!L16 does not contain" in asked.asked[1]
    assert held["result"] == "not_cleared" and held["findings"][0]["quote"] == P1["quote"]
    assert len(held["retried"]) == 1


@pytest.mark.parametrize(
    ("cell", "quote", "right"),
    [
        ("Valuation!B16", "400", True),
        ("Valuation!$B$16", "400.0", True),
        ("Valuation!B16", "4", False),
        ("Valuation!B16", "401", False),
        ("Valuation!C65", "59.07", True),
        ("Valuation!C65", "$59.1", True),
        ("Valuation!C65", "63.70", False),
        ("Valuation!B215", "=B213/B210-1", True),
        ("Valuation!B215", "33.3%", True),
        ("Valuation!B215", "34%", False),
        ("Valuation!L16", "Commercial paper in; operating leases out", True),
        ("Valuation!L16", "leases", True),
        ("Valuation!L16", "lease", False),
        ("Valuation!Z999", "400", False),
        ("Nowhere!B16", "400", False),
        ("Valuation!B16:B17", "400", False),
        ("B16", "400", False),
    ],
)
def test_a_quote_must_be_in_its_cell(
    seen: dcf_judge.Packet, cell: str, quote: str, right: bool
) -> None:
    reply = _reply(P1 | {"cell": cell, "quote": quote})
    assert bool(dcf_judge.parse(seen, reply, DIMENSIONS)[1]) is not right


# --- 6. code decides the result ------------------------------------------------------------------


def test_only_scores_findings_and_blocks_decide(own: KernelStore) -> None:
    praise = {"summary": "Excellent work", "verdict": "cleared", "result": "cleared"}
    right = _grade(own, _reply(scores=dict.fromkeys(DIMENSIONS, 4.0)))
    assert right["result"] == "cleared" and right["reason_code"] is None
    low = _grade(own, _reply(scores={"peers": 3.9}, **praise))
    assert low["result"] == "not_cleared" and "peers scored 3.9" in low["reason"]
    one = _grade(own, _reply(P1, scores=dict.fromkeys(DIMENSIONS, 5), **praise))
    assert one["result"] == "not_cleared" and "1 open P1" in one["reason"]
    assert "Excellent" not in json.dumps(one)
    minor = _grade(own, _reply(P1 | {"severity": "P2"}, verdict="not_cleared"))
    assert minor["result"] == "cleared"


def test_a_block_of_the_gate_stops_a_perfect_grade(
    own: KernelStore, sample: Sample, tmp_path: Path
) -> None:
    path = tmp_path / "blocked.xlsx"
    path.write_bytes(kit.changed(sample[2].read_bytes(), {("Valuation", "C65"): 99.0}))
    asked = _Judge(_reply())
    held = dcf_judge.grade(own, "NOW", JUDGE, asked, on=DAY, path=path)
    assert held["blocks"] and held["result"] == "not_cleared" and "the gate has" in held["reason"]
    assert "block " in asked.asked[0] and held["as_stored"] is False
    # A calibration grade leaves the gate out and is no grade of the company.
    before = len(own.runs(dcf_judge.JOB))
    asked = _Judge(_reply())
    held = dcf_judge.grade(own, "NOW", JUDGE, asked, on=DAY, path=path, gate=False)
    assert held["blocks"] is None and "Results of the gate" not in asked.asked[0]
    assert len(own.runs(dcf_judge.JOB)) == before and len(own.runs(dcf_judge.CALIBRATION)) == 1


def test_the_stored_row_says_what_was_judged_and_by_whom(own: KernelStore) -> None:
    _grade(own, _reply(P1))
    (row,) = own.runs(dcf_judge.JOB)
    held, latest = json.loads(row["detail_json"]), dcf.latest(own, "NOW")
    assert latest is not None and held["run_id"] == latest["id"]
    assert (held["judge_model"], held["author_models"]) == (JUDGE, [WRITER])
    for name in ("workbook_sha256", "rubric_sha256", "skill_sha256"):
        assert len(held[name]) == 64
    assert held["scores"] == dict.fromkeys(DIMENSIONS, 4.5) and held["findings"] == [P1]


# --- 7. the owner accepts a P1 ---------------------------------------------------------------------


def test_the_owner_can_accept_a_p1_with_a_reason_and_never_a_p0(own: KernelStore) -> None:
    def refused(number: int, reason: str, words: str) -> None:
        with pytest.raises(dcf.DcfError, match=words):
            dcf_judge.accept_p1(own, "NOW", number, reason, on=DAY)

    refused(1, "Known", "no DCF workbook grade is stored")
    first = _grade(own, _reply(P1, P1 | {"severity": "P2"}))
    refused(1, "  ", "needs a reason")
    refused(2, "Known", "a P2 needs no acceptance")
    refused(3, "Known", "not number 3")
    held = dcf_judge.accept_p1(own, "NOW", 1, "Lease cost is in operating cost", on=DAY)
    assert held["result"] == "cleared" and held["accepted_from"] == first["id"]
    assert held["findings"] == first["findings"]
    assert held["accepted"] == [
        {"finding": 1, "reason": "Lease cost is in operating cost", "on": DAY}
    ]
    refused(1, "Again", "already accepted")
    assert len(own.runs(dcf_judge.JOB)) == 2  # the first grade stays as it was

    _grade(own, _reply(P1 | {"severity": "P0"}))
    refused(1, "Known", "a P0 can never be accepted")
    # A row that says a P0 was accepted does not clear it.
    forged: dict[str, Any] = {
        "scores": {},
        "findings": [P1 | {"severity": "P0"}],
        "accepted": [{"finding": 1}],
    }
    assert dcf_judge.verdict(forged) == ("not_cleared", "1 open P0")


def test_the_command_accepts_a_p1_without_a_call(
    own: KernelStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _grade(own, _reply(P1))
    monkeypatch.setattr(loop, "protected", lambda now: True)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    assert _cli(tmp_path, "--accept-p1", "1", "--reason", "Known") == 0
    assert '"cleared"' in capsys.readouterr().out


# --- 8. how long a grade holds -----------------------------------------------------------------------


def _new_price(store: KernelStore) -> None:
    day = "2026-11-24"
    row = {"series_key": "price:NOW", "ticker": "NOW", "kind": "price", "observed_on": day}
    row |= {"value": 33.0, "unit": "USD", "currency": "USD", "publisher": "test"}
    row |= {"captured_at": f"{day}T00:00:00+00:00", "detail_json": None, "supersedes_id": None}
    store.add_series([row])
    dcf.refresh(store, "NOW", on=day)
    if store.in_transaction:
        store.commit()


def _standing(store: KernelStore) -> dcf_judge.Standing:
    held = dcf_judge.standing(store, "NOW")
    assert held is not None
    return held


def _lever(store: KernelStore) -> None:
    key = next(k for k in cases.INPUTS if k.startswith("base:") and ":y" in k)
    changes = {key: str(cases.INPUTS[key] * 1.01)}
    dcf.edit(store, "NOW", changes, on="2026-11-24")


def test_a_new_price_keeps_a_grade_and_a_changed_lever_ends_it(own: KernelStore) -> None:
    assert dcf_judge.standing(own, "NOW") is None
    _grade(own, _reply())
    assert (_standing(own).valid, _standing(own).words) == (True, f"judged on {DAY}")
    _new_price(own)
    assert _standing(own).valid
    assert _standing(own).words == f"judged on {DAY}, price updated"
    _lever(own)
    assert not _standing(own).valid and "the model changed" in _standing(own).words
    with pytest.raises(dcf.DcfError, match="no grade in force"):
        dcf_judge.accept_p1(own, "NOW", 1, "Known", on=DAY)


def test_a_changed_layout_or_note_ends_a_grade(
    own: KernelStore, sample: Sample, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _grade(own, _reply())
    monkeypatch.setattr(dcf_judge, "_writers_sha", lambda: "other code")
    assert not _standing(own).valid and "layout or notes" in _standing(own).words
    monkeypatch.undo()
    assert _standing(own).valid

    # The kernel's own file is the workbook of the run; one with another note is not.
    path = tmp_path / "file.xlsx"
    path.write_bytes(sample[2].read_bytes())
    _grade(own, _reply(), path=path)
    assert _standing(own).valid
    path.write_bytes(kit.changed(sample[2].read_bytes(), {("Valuation", "L16"): "Another note"}))
    _grade(own, _reply(), path=path)
    assert not _standing(own).valid and "edited file" in _standing(own).words


def test_each_dcf_module_is_a_writer_of_the_workbook_or_named_here_as_none() -> None:
    """A change to a writer ends a grade, so a new module must be put on one of the two lists."""
    others = {
        "dcf_assume",
        "dcf_check",
        "dcf_import",
        "dcf_judge",
        "dcf_reading",
        "dcf_sheets",
        "dcf_tier",
    }
    found = {p.stem for p in (ROOT / "src/kernel").glob("dcf*.py")}
    assert found - others == set(dcf_judge._WRITERS)  # pyright: ignore[reportPrivateUsage]


def test_the_reader_shows_the_grade_its_date_scores_and_open_findings(own: KernelStore) -> None:
    assert "No independent grade is stored" in reader.dcf_panel(own, "NOW")
    _grade(own, _reply(P1, P1 | {"severity": "P2", "defect": "A small matter."}))
    page = reader.dcf_panel(own, "NOW")
    for words in ("Workbook grade", "Not cleared", f"judged on {DAY}", "Terminal value", "4.5"):
        assert words in page
    assert P1["defect"] in page and "Open" in page and "A small matter." not in page
    dcf_judge.accept_p1(own, "NOW", 1, "Known to me", on=DAY)
    assert f"Accepted on {DAY}: Known to me" in reader.dcf_panel(own, "NOW")
    _lever(own)
    assert "Out of date" in reader.dcf_panel(own, "NOW")


def test_the_hub_and_trust_show_the_grade_outside_the_workbench(
    own: KernelStore, tmp_path: Path
) -> None:
    def head() -> str:
        return reader_v4.dcf_summary(own, own.issuer_id("NOW") or 0, "NOW")

    def titles() -> list[str]:
        waiting = {"trades": 0, "challenges": 0, "alerts": 0}
        return [i.title for i in reader_v4.issues(own, tmp_path, waiting)]

    failed = "1 DCF workbook did not pass the independent check"
    assert "Not graded" in head() and failed not in titles()
    _grade(own, _reply(P1, P1 | {"severity": "P0"}))
    assert "k-pill-bad" in head() and "Grade: not cleared (1 P0, 1 P1 open)" in head()
    assert failed in titles()
    _grade(own, llm.LLMError("timeout"))
    assert "Grade: on hold" in head() and "k-pill-warn" in head() and failed in titles()
    _grade(own, _reply())
    assert "<span class='k-state'" in head() and "Grade: cleared" in head()
    assert failed not in titles()
    _lever(own)
    assert "Grade out of date" in head() and "Grade: cleared" not in head()


def test_a_hold_stands_beside_the_grade_before_it_and_clears_nothing(
    own: KernelStore, sample: Sample, tmp_path: Path
) -> None:
    def shown() -> tuple[str, str, dict[str, Any]]:
        head = reader_v4.dcf_summary(own, own.issuer_id("NOW") or 0, "NOW")
        rows = {r["ticker"]: r for r in dcf_sheets.index(own)}
        return head, reader.dcf_panel(own, "NOW"), rows["NOW"]

    _grade(own, _reply())
    assert _standing(own).earlier is None and shown()[2]["earlier_grade"] is None
    _grade(own, llm.LLMError("timeout"))
    held = _standing(own)
    assert held.result == "hold" and held.earlier is not None
    assert (held.earlier.result, held.earlier.valid) == ("cleared", True)
    head, panel, row = shown()
    assert "Grade: on hold (earlier grade: cleared)" in head and "k-pill-warn" in head
    assert "That does not clear this DCF" in head
    assert (
        panel.index("Hold") < panel.index("The last completed grade was") < panel.index("Cleared")
    )
    assert (row["grade"], row["earlier_grade"]) == ("hold", "cleared")

    # A second hold does not hide it, and a grade of an edited file is not the kernel's own.
    _grade(own, llm.LLMError("timeout"))
    edited = tmp_path / "edited.xlsx"
    edited.write_bytes(kit.changed(sample[2].read_bytes(), {("Valuation", "L16"): "Another note"}))
    _grade(own, _reply(P1 | {"cell": "Valuation!B16", "quote": "400"}), path=edited)
    assert "Grade: for an edited file (earlier grade: cleared)" in shown()[0]
    assert shown()[2]["grade"] == "ungraded"

    # When a lever changes, the earlier grade is for another run, and it says for which.
    _grade(own, llm.LLMError("timeout"))
    _lever(own)
    held = _standing(own)
    assert held.earlier is not None and not held.earlier.valid
    assert "no longer valid for the latest run" in held.earlier.words
    assert "earlier grade out of date" in shown()[0] and "earlier grade: cleared" not in shown()[0]


def test_an_earlier_failed_grade_still_warns_during_a_hold(
    own: KernelStore, tmp_path: Path
) -> None:
    _grade(own, _reply(P1))
    _grade(own, llm.LLMError("timeout"))
    head = reader_v4.dcf_summary(own, own.issuer_id("NOW") or 0, "NOW")
    assert "Grade: on hold (earlier grade: not cleared)" in head and "k-pill-bad" in head
    waiting = {"trades": 0, "challenges": 0, "alerts": 0}
    titles = [i.title for i in reader_v4.issues(own, tmp_path, waiting)]
    assert "1 DCF workbook did not pass the independent check" in titles


# --- 9. the calibration cases ------------------------------------------------------------------------


def test_the_new_files_pass_the_public_boundary() -> None:
    tree = runpy.run_path(str(ROOT / "execution/verify_public_tree.py"))
    content = cast(Callable[[str, bytes], set[str]], tree["content_violation_categories"])
    named = cast(Callable[[str], str | None], tree["forbidden_path_category"])
    files = (
        *("src/kernel/dcf_judge.py", "src/kernel/evals/dcf_workbook_cases.json"),
        *("src/kernel/evals/rubrics/dcf_workbook.md", "src/kernel/skills/dcf-judge/SKILL.md"),
        *("src/kernel/tests/dcf_judge_cases.py", "src/kernel/tests/test_dcf_judge.py"),
    )
    for name in files:
        assert named(name) is None and content(name, (ROOT / name).read_bytes()) == set(), name
    assert '"shares"' not in cases.FILE.read_text("utf-8")


def test_the_prompt_names_no_hidden_case() -> None:
    prompt = f"{loop.skill('dcf-judge')}\n{TEXT}".lower()
    hidden = [c for c in cases.CASES.values() if c["hidden"]]
    assert len(hidden) >= 2
    for case in hidden:
        assert [w for w in case["words"] if w in prompt] == []
        assert case["words"] and case["defect"].lower() not in prompt


def test_the_rubric_has_the_seven_dimensions_and_the_skill_asks_for_each() -> None:
    named = "structure calculation terminal_value citations peers calibration honesty"
    assert " ".join(DIMENSIONS) == named
    skill = loop.skill("dcf-judge")
    for name in (*DIMENSIONS, *dcf_judge.QUESTIONS):
        assert f'"{name}"' in skill


@pytest.fixture(scope="module")
def clean(tmp_path_factory: pytest.TempPathFactory) -> Reading:
    store, path = cases.build(cases.CASES["clean"], tmp_path_factory.mktemp("clean") / "clean")
    store.close()
    return Reading(path)


@pytest.mark.parametrize("name", cases.CASES)
def test_each_case_builds_and_a_right_reply_finds_its_defect(
    name: str, clean: Reading, tmp_path: Path
) -> None:
    case = cases.CASES[name]
    store, path = cases.build(case, tmp_path / name)
    read = Reading(path)
    cells = read.typed.keys() | clean.typed.keys()
    differ = {k for k in cells if read.typed.get(k) != clean.typed.get(k)}
    wanted = sum(ord(e["columns"][-1]) - ord(e["columns"][0]) + 1 for e in case["edits"])
    assert len(differ) == wanted
    assert wanted or name in ("clean", "thesis_break_not_disclosed")

    findings: list[dict[str, Any]] = []
    if case["severity"]:
        tab, row = sorted(cases.expected(case, clean))[0]
        at = f"{tab}!{a1(row, 1)}"
        findings = [P1 | {"cell": at, "quote": str(read.typed[tab, row, 1]), "evidence": [at]}]
        findings[0] |= {"severity": case["severity"][0], "defect": case["defect"]}
    asked = _Judge(_reply(*findings))
    held = dcf_judge.grade(store, "NOW", JUDGE, asked, on=DAY, path=path, gate=False)
    store.close()
    assert held["result"] == ("not_cleared" if findings else "cleared"), held["reason"]
    assert cases.caught(case, held, clean)
    away = [P1 | {"cell": "Model!A5", "evidence": ["Model!A5"]}]
    assert not cases.caught(case, held | {"findings": away}, clean)
    if findings:  # the right row and severity with other words is another finding
        other = [findings[0] | {"defect": "The figure has no unit.", "effect": "It is unclear."}]
        assert not cases.caught(case, held | {"findings": other}, clean)
        assert cases.caught(case, held, read)  # the case's own file can have another row label
    # The proof of the defect is in the packet, and its description is not.
    assert case["defect"] is None or case["defect"] not in asked.asked[0]
    for x in (*case.get("series", []), *case.get("checks", []), *case.get("facts", [])):
        shown = x.get("series_key") or x.get("line_key") or x["excerpt"]
        assert shown in asked.asked[0]


FALSE_ALARMS = {  # what a live judge said of an earlier clean control, whose inputs were wrong
    "year to date": (
        "The operating cash flow, capital expenditure and stock compensation of the year to date "
        "are not the sums of the filed quarters.",
        "The first forecast year takes out too little, so the value per share is too high.",
    ),
    "negative shares": (
        "The bull case buys back more shares than exist: basic shares fall to -5.2 million.",
        "Free cash flow per share and the ten-year return of the bull case have no meaning.",
    ),
}


def test_a_fault_of_the_clean_file_is_no_defect_of_a_case(clean: Reading) -> None:
    """A judge that points everywhere with one true remark must not score on every case."""
    for case in cases.CASES.values():
        if not case["severity"]:
            continue
        rows = [f"{tab}!B{row}" for tab, row in cases.expected(case, clean)]
        for defect, effect in FALSE_ALARMS.values():
            found = {"cell": rows[0], "evidence": rows, "defect": defect, "effect": effect}
            graded = {"findings": [P1 | found | {"severity": s} for s in ("P0", "P1")]}
            assert not cases.caught(case, graded | {"scores": {"peers": 4}}, clean), case["id"]


SAID = {  # by case: what is wrong there in other words, and a remark that is not the defect
    "sbc_charged_twice": (
        (
            "Operating income deducts stock compensation twice.",
            "The formula subtracts 2*G211, so SBC is double counted.",
        ),
        "Stock compensation sits beside two times tables; its label is unclear",
    ),
    "wrong_citation_period": (
        (
            "The cite [f:5] is a revenue actual, not guidance",
            "The 2026 guidance is cited to the prior year: revenue of $950.0 million for FY2025.",
        ),
        "The source of the 2025 guidance is not dated",
    ),
    "security_peer_in_median": (
        (
            "CRWD is a security vendor and stands in the application software median.",
            "CrowdStrike is of an excluded sector but is a peer here.",
        ),
        "CRWD has a multiple of 70 that is too old for the median",
    ),
    "own_multiple_conflict_omitted": (
        (
            "The company's own multiple shows n/a, but its trailing percentile of 4% is stored.",
            "The rows are n/a without a reason although the history of the multiple is on file.",
        ),
        "This company now shows n/a, so a multiple is absent",
    ),
    "thesis_break_not_disclosed": (
        (
            "The workbook says no thesis is stored, but subscription growth of 14% broke the limit.",
            "It hides a breach of the thesis: growth is under 18%.",
        ),
        "No thesis is stored, so thesis limits are missing",
    ),
    "hidden_note_against_repayment": (
        (
            "The note says the full 100 stays outstanding, but the row repays it in 2028.",
            "The text contradicts the formulas, which show the loan repaid.",
        ),
        "The note on debt repayment states no source",
    ),
    "hidden_currency_of_debt": (
        (
            "The funded debt of 400 is stated in EUR by its cite and used as dollars.",
            "The notes are in euros and are not converted.",
        ),
        "The cell does not name its currency",
    ),
}


def test_a_grade_scores_only_when_it_states_the_fact_of_the_defect(clean: Reading) -> None:
    """The right row, a right severity and the subject of the case are not enough."""
    assert SAID.keys() == {k for k, c in cases.CASES.items() if c["severity"]}
    for name, (right, wrong) in SAID.items():
        case = cases.CASES[name]
        rows = [f"{tab}!B{row}" for tab, row in cases.expected(case, clean)]
        found = P1 | {"cell": rows[0], "evidence": rows, "severity": case["severity"][-1]}
        for words, want in ((right[0], True), (right[1], True), (wrong, False)):
            graded = {"findings": [found | {"defect": words, "effect": "It can mislead."}]}
            assert cases.caught(case, graded, clean) is want, (name, words)


def test_the_clean_control_is_right(tmp_path: Path) -> None:
    store, path = cases.build(cases.CASES["clean"], tmp_path)
    run = dcf.latest(store, "NOW")
    assert run is not None
    report = dcf_check.check(store, run, path, on=DAY)
    names = {"operating_cash_flow": "net_cash_from_operating", "capex": "capital_expenditure"}
    names["sbc"] = "stock_based_compensation"
    ends = ("2026-03-31", "2026-06-30", "2026-09-30")
    for key, metric in names.items():
        filed = dcf_readiness.reported(store, "NOW", [f"fin:{metric}"], DAY)
        total = sum(f.value for f in filed if f.period_end in ends and f.period_type != "FY")
        assert cases.INPUTS[f"ytd:{key}_m"] * 1e6 == pytest.approx(abs(total)), key
    held = dcf_readiness.reported(store, "NOW", ["fin:revenue"], DAY)
    of = {(f.period_end, f.period_type): float(f.value) / 1e6 for f in held}
    review = dcf.review_state(store, run, DAY)
    store.close()
    raised = {f.id for f in report.flags}
    assert not report.blocks and not raised & {"A4", "A9", "R4", "R5", "R13", "R14"}
    assert review.state == "ok" and review.price == cases.PRICE
    read = Reading(path)
    # The fourth quarter that the forecast leaves goes on from the filed ones.
    year = {
        x.label: float(v)
        for x in read.under("Model", "Base case")
        if is_number(v := read.figure(x, 7))
    }
    before = of["2025-12-31", "FY"] - sum(
        v for k, v in of.items() if k[0][:4] == "2025" and k[1] != "FY"
    )
    revenue = year["Revenue"] - sum(v for k, v in of.items() if k[0][:4] == "2026")
    assert 1.08 < revenue / before < 1.20
    done = {k: cases.INPUTS[f"ytd:{k}_m"] for k in ("operating_cash_flow", "capex", "sbc")}
    cash = done["operating_cash_flow"] - done["capex"] - done["sbc"]
    for label, part in (
        ("Owner free cash flow", cash),
        ("Stock compensation", done["sbc"]),
        ("Capital expenditure", done["capex"]),
    ):
        assert 0.7 < (year[label] - part) / (part / 3) < 1.3, label
    counts = [x for x in read.lines if x.tab == "Model" and x.label.startswith("Basic shares")]
    assert len(counts) >= 3
    figures = [v for x in counts for c in range(2, 18) if is_number(v := read.figure(x, c))]
    assert min(figures) > dcf_drivers.SHARE_FLOOR * cases.INPUTS["basic_shares_m"]


@pytest.mark.recalc
def test_the_clean_control_recalculates(tmp_path: Path) -> None:
    store, path = cases.build(cases.CASES["clean"], tmp_path)
    store.close()
    assert kit.differences(path) == []


# --- a fault that the judge's packet showed ------------------------------------------------------------


def test_a_note_says_that_nothing_uses_a_row_only_when_nothing_does(sample: Sample) -> None:
    read = Reading(sample[2])
    words = "No value and no return of this run uses it"
    rows = {(t, r) for (t, r, _), v in read.typed.items() if v == words}
    ends = [
        (x.tab, x.number, c)
        for heading in ("From cash flow to value", "Returns")
        for x in read.under("Valuation", heading)
        for c in range(2, 6)
        if (x.tab, x.number, c) in read.typed
    ]
    assert rows and ends
    assert not rows & {(t, r) for t, r, _ in read.ancestors(*ends)}
