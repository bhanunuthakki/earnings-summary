"""The on-request lenses (bear case, red team, exec pay) and the model-eval loop, with fake
writers and synthetic issuers: no network, no LLM."""

from __future__ import annotations

import datetime as dt
import hashlib
import itertools
import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from kernel import acquire, extract, lenses, llm, loop, modeleval
from kernel.store import KernelStore

TODAY = dt.date(2026, 11, 29)
PROXY = (
    b"<html><p>The annual bonus pays on revenue of $120 million and on operating margin.</p>"
    b"<p>Performance stock units vest on relative total shareholder return.</p></html>"
)
BEAR = """The strongest risk is pricing.

### 1. Seat cuts at large customers shrink net expansion
Management called demand "steady" in the call.
- Leading indicator: net retention below the prior print
- Refuted if: management reports seat growth at its top customers

### Usage pricing cannibalises seats
- **Leading indicator**: a usage mix disclosure
- **Refuted if**: seat pricing holds

## Out of scope
- Regulation.
"""
RED = """The case is not judged here.

## shared_factor: One driver behind two names
Severity: high
Attack: The thesis and another holding both depend on one ad market.
Question: What share of revenue depends on that market?
Proposed change: Add a break rule on that exposure.

## missed upside: No add rule
Severity: extreme
Attack: The owner has sell rules and no buy rule.
Question: At what price would you add?
Proposed change: Encode an add rung.

## style_drift: missing lines
Attack: only one line.
"""


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    yield kernel
    kernel.close()


def _proxy(store: KernelStore) -> int:
    store.begin()
    got = acquire.store_bytes(
        store,
        ticker="ACME",
        source="sec_edgar",
        kind=acquire.PROXY_KIND,
        url="https://www.sec.gov/Archives/acme/def14a.htm",
        content=PROXY,
        period_end="2026-04-20",
    )
    assert got.document_id is not None
    extract.document(store, got.document_id)
    store.commit()
    return got.document_id


def test_lens_rotation_matches_legacy() -> None:
    def legacy(ticker: str, day: dt.date) -> str:  # src/redteam/engine.py lens_for
        seed = int(hashlib.sha256(ticker.upper().encode("utf-8")).hexdigest(), 16)
        return lenses.RED_TEAM_LENSES[(seed + day.year * 12 + day.month) % 5]

    months = [dt.date(2026, m, 1) for m in range(1, 13)]
    assert all(lenses.lens_for(t, d) == legacy(t, d) for t in ("NOW", "nu") for d in months)
    picked = [lenses.lens_for("NOW", d) for d in months]
    assert all(a != b for a, b in itertools.pairwise(picked))  # never twice running


def test_red_team_items_parse_and_forced_response(store: KernelStore) -> None:
    found = lenses.items(RED)
    assert [(i["lens"], i["severity"]) for i in found] == [
        ("shared_factor", "high"),
        ("missed_upside", "med"),  # an unknown severity falls back to med
    ]
    ids = lenses.record_items(store, "ACME", found, None, "2026-11")
    assert lenses.attacked(store, "ACME", "2026-11")
    with pytest.raises(ValueError, match="reason"):
        lenses.respond(store, ids[0], "refute")
    assert lenses.respond(store, ids[0], "refute", "Ad exposure is small")["follow_up"] is None
    assert lenses.respond(store, ids[1], "defer")["action"] == "defer"
    with pytest.raises(ValueError, match="deferred once"):
        lenses.respond(store, ids[1], "defer")
    follow_up = lenses.respond(store, ids[1], "accept")["follow_up"]
    dec = store.decisions(ids=[follow_up])[0]
    assert dec["action"] == "hold" and "add rung" in str(dec["notes"])
    assert {r["status"] for r in store.journal(ids=ids)} == {"resolved"}


def test_red_team_skips_a_month_already_attacked(store: KernelStore) -> None:
    lenses.record_items(store, "ACME", lenses.items(RED), None, "2026-11")
    got = lenses.write(store, "red_team", "acme", lambda p, t: "", today=TODAY, model=None)
    assert got.status == "skipped"
    unknown = lenses.write(store, "bear_case", "ZZZZ", lambda p, t: "", today=TODAY, model=None)
    assert unknown.status == "no_source"


def test_exec_pay_through_the_gate_with_one_revision(store: KernelStore) -> None:
    _proxy(store)
    bundle = lenses.evidence(store, "exec_pay", "ACME", TODAY)
    assert bundle["proxy"]["period_end"] == "2026-04-20"
    cite = next(p["cite"] for p in bundle["passages"] if "$120 million" in p["text"])
    replies = iter(
        [
            "Pay works against the thesis: the bonus pays on revenue of $150 million.",
            f"Pay works against the thesis: the bonus pays on revenue of $120 million {cite}.",
        ]
    )
    asked: list[str] = []

    def writer(prompt: str, ticker: str) -> str:
        asked.append(prompt)
        return next(replies)

    got = lenses.write(store, "exec_pay", "ACME", writer, today=TODAY, model="m")
    assert got.status == "saved" and got.period_end == "2026-04-20" and len(asked) == 2
    assert "Kernel executive-pay alignment" in asked[0]
    again = lenses.write(store, "exec_pay", "ACME", writer, today=TODAY, model="m")
    assert (again.status, again.artifact_id, len(asked)) == ("reused", got.artifact_id, 2)
    empty = lenses.write(
        store, "exec_pay", "ACME", lambda p, t: " ", today=TODAY, model="m", force=True
    )
    assert (empty.status, empty.reason) == ("refused", "empty reply")
    body = f"A second reading: the bonus pays on revenue of $120 million {cite}."
    forced = lenses.write(
        store, "exec_pay", "ACME", lambda p, t: body, today=TODAY, model="m", force=True
    )
    assert forced.status == "saved" and forced.artifact_id != got.artifact_id


def test_exec_pay_needs_a_stored_proxy(store: KernelStore) -> None:
    store.ensure_issuer("ACME")
    store.commit()
    got = lenses.write(store, "exec_pay", "ACME", lambda p, t: "x", today=TODAY, model=None)
    assert got.status == "no_source"


# --------------------------------------------------------------------------- model eval


def _case(n: int) -> dict[str, object]:
    return {
        "id": f"exec_pay:ACME:{n}",
        "purpose": "exec_pay",
        "ticker": "ACME",
        "period_end": "2026-04-20",
        "verdict_period": "2026-04-20",
        "require_case": False,
        "prompt": f"case {n}",
        "prompt_sha256": str(n),
    }


def _complete(replies: dict[str, str], judge: str = '{"winner": "tie"}') -> modeleval.Complete:
    def complete(prompt: str, model: str, ticker: str) -> llm.Completion:
        if "<response_a>" in prompt:
            return llm.Completion(text=judge, model=model)
        if replies[model] == "error":
            raise llm.LLMError("timeout", model=model)
        return llm.Completion(text=replies[model], model=model, elapsed_ms=5, cost_usd=0.01)

    return complete


def test_eval_gate_loss_needs_no_judge_and_ties_switch_down(store: KernelStore) -> None:
    store.ensure_issuer("ACME")
    store.commit()
    good = "The pay design rewards the thesis."
    refused = modeleval.contest(
        store,
        [_case(1)],
        incumbent="big",
        candidate="small",
        judge="j",
        complete=_complete({"big": good, "small": "Revenue was $150 million."}),
    )
    assert (refused.candidate_refused, refused.judgments, refused.orders["ab"]) == (1, 0, [0, 1, 0])
    out = modeleval.run(
        store,
        [_case(n) for n in range(4)],
        candidate="small",
        complete=_complete({"big": good, "small": good}),
        incumbent="big",
        judge="j",
    )
    assert [o["recommendation"] for o in out] == [modeleval.SWITCH]
    detail = json.loads(store.runs(modeleval.JOB)[-1]["detail_json"])
    assert (detail["judgments"], detail["label"], detail["spend"]["candidate"][0]) == (
        8,
        "parity",
        4,
    )
    errored = modeleval.run(
        store,
        [_case(1)],
        candidate="small",
        complete=_complete({"big": good, "small": "error"}),
        incumbent="big",
        judge="j",
    )
    assert errored[0]["recommendation"] == modeleval.HOLD


@pytest.mark.parametrize(
    ("purpose", "refusals", "calls", "refused"),
    [
        ("readout", 0, 1, False),
        ("readout", 1, 2, False),
        ("readout", 2, 3, False),
        ("readout", 99, loop.REVISIONS + 1, True),
        ("exec_pay", 0, 1, False),
        ("exec_pay", 1, 2, False),
        ("exec_pay", 2, 2, True),  # the third draft would pass, but only a readout gets one
        ("exec_pay", 99, 2, True),
    ],
)
def test_eval_writer_gets_the_revisions_production_gives(
    store: KernelStore, purpose: str, refusals: int, calls: int, refused: bool
) -> None:
    store.ensure_issuer("ACME")
    store.commit()
    good, bad = "The pay design rewards the thesis.", "Revenue was $150 million."
    prompts: list[str] = []

    def complete(prompt: str, model: str, ticker: str) -> llm.Completion:
        prompts.append(prompt)
        return llm.Completion(text=bad if len(prompts) <= refusals else good, model=model)

    out = modeleval.write(store, _case(1) | {"purpose": purpose}, "small", complete)
    assert (out.calls, len(prompts), out.refused) == (calls, calls, refused)
    assert out.body == (bad if refused else good)
    assert all(bad in prompt for prompt in prompts[1:])  # each revision sees the refused body


@pytest.mark.parametrize(
    ("purpose", "extra", "calls", "refused"),
    [
        ("research", "", 3, False),  # a wrong currency label gets a memo its second revision
        ("exec_pay", "", 2, False),
        ("research", " Margins rose 12%.", 3, True),  # the label is all that is forgiven
    ],
)
def test_eval_heals_a_currency_label_as_production_does(
    store: KernelStore, purpose: str, extra: str, calls: int, refused: bool
) -> None:
    store.ensure_issuer("ACME")
    store.ensure_metrics([{"key": "fin:revenue", "family": "financial", "label": "Revenue"}])
    fact_id = store.insert_one(
        "facts",
        {"issuer_id": store.issuer_id("ACME"), "metric_key": "fin:revenue", "dims_json": "{}",
         "period_end": "2026-03-31", "period_type": "Q1", "value": 9.0e9, "unit": "TWD",
         "currency": "TWD", "kind": "reported", "status": "admitted", "extractor": "test"},
    )  # fmt: skip
    store.commit()
    prompts: list[str] = []

    def complete(prompt: str, model: str, ticker: str) -> llm.Completion:
        prompts.append(prompt)
        return llm.Completion(text=f"Revenue was US$9.0 billion [f:{fact_id}].{extra}", model=model)

    out = modeleval.write(store, _case(1) | {"purpose": purpose}, "small", complete)
    assert (out.calls, out.refused) == (calls, refused)
    assert out.body == f"Revenue was TWD9.0 billion [f:{fact_id}].{extra}"
    assert "No USD figure for it is on file" in prompts[1]  # the store's part of a revision


def test_a_metered_candidate_records_tokens_cost_and_the_cap(store: KernelStore) -> None:
    store.ensure_issuer("ACME")
    store.commit()

    def complete(prompt: str, model: str, ticker: str) -> llm.Completion:
        if model == "gemini-4-neon":  # an empty answer: an error that still cost tokens
            raise llm.LLMError("empty_answer", model=model, input_tokens=1000,
                               output_tokens=40_000, cost_usd=0.603)  # fmt: skip
        return llm.Completion(text="The pay design rewards the thesis.", model=model)

    modeleval.run(store, [_case(1)], candidate="gemini-4-neon", complete=complete,
                  incumbent="big", judge="j", note={"candidate_spend_cap_usd": 15.0})  # fmt: skip
    detail = json.loads(store.runs(modeleval.JOB)[-1]["detail_json"])
    assert detail["candidate_errors"] == 1 and detail["candidate_spend_cap_usd"] == 15.0
    assert detail["spend"]["candidate"] == [0, 0, 0.603, 1000, 40_000]


def test_eval_decide_labels() -> None:
    def tally(**kw: object) -> modeleval.Tally:
        t = modeleval.Tally()
        for k, v in kw.items():
            setattr(t, k, v)
        return t

    assert modeleval.decide(tally())[1] == "no_cases"
    assert modeleval.decide(tally(attempted=4, candidate_errors=2))[1] == "candidate_errored"
    assert modeleval.decide(tally(attempted=4, judgments=8, judge_errors=4))[1] == "judge_degraded"
    assert modeleval.decide(tally(attempted=4, judged=3))[1] == "insufficient_data"
    assert modeleval.decide(tally(attempted=4, judged=4, candidate_refused=2))[1] == "gate_refused"
    lost = {"ab": [1, 3, 0], "ba": [2, 2, 0]}
    assert modeleval.decide(tally(attempted=4, judged=4, orders=lost))[0] == modeleval.KEEP
    even = {"ab": [2, 1, 1], "ba": [1, 1, 2]}
    assert modeleval.decide(tally(attempted=4, judged=4, agreed=1, orders=even))[1] == "mixed"
    won = {"ab": [3, 0, 1], "ba": [4, 0, 0]}
    assert (
        modeleval.decide(tally(attempted=4, judged=4, agreed=3, orders=won))[0] == modeleval.SWITCH
    )


def test_eval_capture_freezes_lens_prompts_and_status_streak(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _proxy(store)
    bundle = lenses.evidence(store, "exec_pay", "ACME", TODAY)
    cite = next(p["cite"] for p in bundle["passages"] if "$120 million" in p["text"])
    body = f"The bonus pays on revenue of $120 million {cite}."
    assert (
        lenses.write(store, "exec_pay", "ACME", lambda p, t: body, today=TODAY, model="m").status
        == "saved"
    )
    store.add_to_list("evaluation", "ACME", added_at="2026-01-01")
    store.commit()
    made = modeleval.capture(store, tmp_path / "cases", ["exec_pay"])
    assert made == ["exec_pay:ACME:2026-04-20"]
    case = modeleval.load(tmp_path / "cases")[0]
    assert "Kernel executive-pay alignment" in case["prompt"] and case["artifact_id"] is not None
    monkeypatch.setattr(llm, "MODEL", "big")
    for _ in range(modeleval.STREAK):
        modeleval.run(
            store,
            [dict(case, id=f"c{n}", prompt_sha256=str(n)) for n in range(4)],
            candidate="small",
            complete=_complete({"big": body, "small": body}),
            incumbent="big",
            judge="j",
        )
    ready = modeleval.status(store)[0]
    assert (ready["purpose"], ready["switch_streak"], ready["ready"]) == ("exec_pay", 3, True)
    assert (
        modeleval.wilson_lower_bound(24, 24)
        > modeleval.WILSON_LB
        > modeleval.wilson_lower_bound(3, 4)
    )


def test_eval_capture_reads_the_kernel_ask_set_by_default() -> None:
    import argparse

    from kernel import lens_cli

    parser = argparse.ArgumentParser()
    lens_cli.register(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["eval", "capture", "--db", "k.db", "--cases", "c"])
    assert args.ask_set == lens_cli.ASK_SET
    held = json.loads(lens_cli.ASK_SET.read_text(encoding="utf-8"))
    assert len(held["questions"]) >= 30  # the K6 exit-check questions become ask cases


def test_owner_thesis_derives_live_roster_status_and_drops_stale_json_verdict(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lens evidence derives roster status from live SQLite and never forwards stale static
    ``verdict`` or ``_status`` fields from a thesis JSON file."""
    from kernel import thesis

    root = tmp_path / "holdings"
    root.mkdir()
    (root / "ACME.json").write_text(
        json.dumps(
            {
                "ticker": "ACME",
                "_status": "evaluation",
                "verdict": "Evaluation",
                "flags": ["DCF_PARAMS_PENDING"],
                "thesis": "Foundry monopoly.",
                "key_driver": "Leading-edge wafer volume.",
            }
        ),
        encoding="utf-8",
    )
    real_get = thesis.get

    def _get(ticker: str, r: Path = root) -> thesis.Thesis | None:
        return real_get(ticker, r)

    monkeypatch.setattr(thesis, "get", _get)

    store.begin()
    store.add_to_list("evaluation", "ACME", added_at="2026-11-01")
    store.commit()
    eval_bundle = lenses.evidence(store, "red_team", "ACME", TODAY)
    owner = eval_bundle["owner_thesis"]
    assert owner["roster_status"] == "evaluation"
    assert "verdict" not in owner and "_status" not in owner and "flags" not in owner

    store.begin()
    store.set_portfolio(["ACME"])
    store.commit()
    held_bundle = lenses.evidence(store, "red_team", "ACME", TODAY)
    assert held_bundle["owner_thesis"]["roster_status"] == "portfolio"
    assert "verdict" not in held_bundle["owner_thesis"]


def test_earlier_quarter_red_team_items_stay_open_and_carry_age_tag(store: KernelStore) -> None:
    """M-75: open red-team questions never auto-close; earlier-quarter ones get tagged
    'from an earlier quarter' while current-cycle ones carry no stale tag."""
    store.begin()
    iid = store.ensure_issuer("ACME")
    store.insert_rows(
        "journal",
        [
            {
                "issuer_id": iid,
                "kind": "question",
                "status": "open",
                "body": "Old Q2 red-team challenge",
                "detail_json": json.dumps({"source": "red_team", "month": "2026-08"}),
                "created_at": "2026-08-15T00:00:00+00:00",
            },
            {
                "issuer_id": iid,
                "kind": "question",
                "status": "open",
                "body": "Fresh Q3 red-team challenge",
                "detail_json": json.dumps({"source": "red_team", "month": "2026-11"}),
                "created_at": "2026-11-15T00:00:00+00:00",
            },
        ],
    )
    store.commit()
    open_rows = store.journal(issuer_id=iid, status="open")
    tagged = lenses.annotate_quarter_age(open_rows, "2026-09-30")
    by_body = {r["body"]: r["quarter_age"] for r in tagged}
    assert by_body["Old Q2 red-team challenge"] == "from an earlier quarter"
    assert by_body["Fresh Q3 red-team challenge"] is None
    # Never auto-closed
    assert len(store.journal(issuer_id=iid, status="open")) == 2
