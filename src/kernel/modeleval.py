"""``kernel eval``: the owner's model-eval procedure for the kernel's LLM purposes: readout,
prebrief, research, ask and the lenses. ``directives/model_policy.md`` owns the judge rules.

- ``capture`` freezes the case set: for each purpose, the evidence of its newest saved artifacts
  rebuilt into the exact writer prompt (Ask: questions from an Ask set), one JSON file per case
  in a folder outside the repository (the prompts hold owner data).
- ``run`` has the incumbent and the candidate write every case from the same prompt, with the
  gate-driven revisions production gives: up to two for a readout (``loop.REVISIONS``), one for
  every other purpose, and a second for a research memo that still has a wrong currency label
  (``research.last_attempt``). The gate comes first: a refused body is a deterministic loss, judged by
  no model; a transport failure is an error, not a loss. Pairs that both pass go brand-blind to
  the judge twice, in both orders. Each (purpose, candidate) gets exactly one recommendation,
  ``SWITCH_DOWN``, ``KEEP_INCUMBENT`` or ``HOLD``, stored as a ``runs`` row (job
  ``model_eval``) with its counts, error rates, agreement, latency and cost. The judge comes
  from a family that wrote neither side (``judge_model_for``); when there is none, the verdict
  says so in ``judge_independence``. A run that meets a subscription limit stops there and
  records what is left as ``queued``: a pause is not a verdict.
- ``status`` lists the verdicts and whether a candidate is ready: three SWITCH_DOWN verdicts in
  a row (no-evidence HOLDs are neutral) whose pooled parity has a 95% Wilson lower bound of at
  least 0.70 (legacy ``apply_model_switches``). The kernel never switches its own model; the
  owner does, with ``kernel harness set``.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from kernel import (
    artifacts,
    ask,
    call_kpis,
    commitments,
    dcf,
    dcf_assume,
    decisions,
    deck_notes,
    harness,
    lenses,
    llm,
    loop,
    passages,
    prebrief,
    research,
    sweep,
    tenets,
    thesis,
)
from kernel.judge import CROSS as CROSS
from kernel.judge import JUDGES, QUEUED, judge_model_for, parse_json, queue, record
from kernel.judge import NO_THIRD as NO_THIRD
from kernel.judge import PINNED_SAME as PINNED_SAME
from kernel.judge import Judge as Judge
from kernel.judge import family as family
from kernel.store import KernelStore

JOB = "model_eval"
POLICY = "kernel-eval@2"  # 2: materiality in eval-judge rubric
WRITING = {
    "readout": loop.KIND,
    "prebrief": prebrief.KIND,
    "research": research.KIND,
    "ask": "ask",
    **{kind: kind for kind in lenses.KINDS},
}
READING = {
    "commitments": "commitments",
    "call_kpis": "call_kpis",
    "deck_notes": "deck_notes",
    "tone": "transcript_qa_judgment",
}
DCF_PURPOSES = {"dcf": "dcf_assumptions"}
OWNER_PURPOSES = {
    "portfolio": "portfolio",
    "decision_clarity": "decision_clarity",
    "tenet_distill": "tenet_distill",
}
PRIVATE_PURPOSES = OWNER_PURPOSES
KINDS = {**WRITING, **READING, **DCF_PURPOSES, **OWNER_PURPOSES}
NO_JUDGE_DETERMINISTIC = "not_used_deterministic"
NO_JUDGE_PRIVATE = "none_private_local_only"
SWITCH, KEEP, HOLD = "SWITCH_DOWN", "KEEP_INCUMBENT", "HOLD"
NEUTRAL = {"no_cases", "candidate_errored", "judge_degraded", "insufficient_data"}
MIN_N, PARITY, AGREEMENT, ERROR_RATE = 4, 0.8, 0.6, 0.5
STREAK, WILSON_LB = 3, 0.70
TASK_CHARS = 80_000  # the judge sees the head of the task prompt (aligned with ownerbar)
Complete = Callable[[str, str, str], llm.Completion]  # (prompt, model, ticker); raises LLMError
PdfComplete = Callable[[str, str, str, Sequence[bytes]], llm.Completion]
_SKILL_BLOCK = re.compile(r"<skill>\n.*?\n</skill>", re.DOTALL)


@dataclass
class Written:
    body: str = ""
    error: str | None = None
    refused: bool = False
    calls: int = 0
    elapsed_ms: int = 0
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class Tally:
    attempted: int = 0
    candidate_errors: int = 0
    incumbent_errors: int = 0
    both_refused: int = 0
    candidate_refused: int = 0
    incumbent_refused: int = 0
    judgments: int = 0
    judge_errors: int = 0
    agreed: int = 0
    judged: int = 0
    judged_by: str | None = None  # the model that answered as the judge
    orders: dict[str, list[int]] = field(
        default_factory=lambda: {"ab": [0, 0, 0], "ba": [0, 0, 0]}
    )  # [candidate wins, incumbent wins, ties]
    cases: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    spend: dict[str, list[float]] = field(
        default_factory=lambda: {"incumbent": [0, 0, 0, 0, 0], "candidate": [0, 0, 0, 0, 0]}
    )  # [calls, elapsed ms, cost usd, input tokens, output tokens (thinking included)]


# --------------------------------------------------------------------------- capture


def _tickers(store: KernelStore) -> list[str]:
    return loop.covered(store)


def case_prompt(
    store: KernelStore, purpose: str, ticker: str, period: str, made: dt.date
) -> tuple[str, str] | None:
    """The writer prompt for one saved artifact's inputs, and the verdict quarter it cites."""
    if purpose == "readout":
        return loop.prompt(loop.readout_evidence(store, ticker, period, made)[0]), period
    if purpose == "prebrief":
        plan = prebrief.schedule(store, ticker)
        if plan is None or plan.period_end != period:
            return None
        return prebrief.prompt(prebrief.bundle(store, plan, made)), plan.last_period
    if purpose == "research":
        return research.prompt(research.evidence(store, ticker, made)), period
    bundle = lenses.evidence(store, purpose, ticker, made)
    return (lenses.prompt(purpose, bundle), period) if bundle else None


def _dump_passages(items: Sequence[passages.Passage]) -> list[dict[str, Any]]:
    return [
        {
            "passage_id": p.passage_id,
            "document_id": p.document_id,
            "kind": p.kind,
            "text": p.text,
            "speaker": p.speaker,
            "speaker_title": p.speaker_title,
            "speaker_role": p.speaker_role,
            "seq": p.seq,
            "current": p.current,
        }
        for p in items
    ]


def _load_passages(raw: Sequence[Mapping[str, Any]]) -> list[passages.Passage]:
    return [
        passages.Passage(
            passage_id=int(p["passage_id"]),
            document_id=int(p.get("document_id") or 0),
            kind=str(p.get("kind") or "document_text"),
            speaker=cast("str | None", p.get("speaker")),
            speaker_role=cast("str | None", p.get("speaker_role")),
            seq=int(p["seq"]) if isinstance(p.get("seq"), int) else None,
            current=p.get("current") if isinstance(p.get("current"), bool) else None,
            text=str(p.get("text") or ""),
            speaker_title=cast("str | None", p.get("speaker_title")),
        )
        for p in raw
    ]


def capture(
    store: KernelStore,
    folder: Path,
    purposes: Sequence[str],
    *,
    per_purpose: int = 3,
    ask_items: Sequence[Mapping[str, Any]] = (),
) -> list[str]:
    """Write one case file per frozen prompt; return the case ids."""
    folder.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    made: list[str] = []

    def keep(case: dict[str, Any]) -> None:
        hash_src = str(case.get("prompt") or json.dumps(case, sort_keys=True, default=str))
        case |= {"captured_at": stamp, "prompt_sha256": _sha(hash_src)}
        name = re.sub(r"[^A-Za-z0-9_.-]", "_", case["id"]) + ".json"
        (folder / name).write_text(json.dumps(case, indent=1), "utf-8")
        made.append(case["id"])

    for purpose in purposes:
        if purpose == "ask":
            for item in [
                i
                for i in ask_items
                if not i.get("expect", {}).get("refuse")
                and str(i.get("ticker", "")).upper() != ask.PORTFOLIO
            ][:per_purpose]:
                ticker = str(item["ticker"]).upper()
                issuer_id = store.issuer_id(ticker)
                period = item.get("period_end") or (
                    ask.latest_period(store, issuer_id) if issuer_id else None
                )
                if issuer_id is None or period is None:
                    continue
                bundle = ask.bundle(store, ticker, str(item["question"]), period)
                asked = ask.prompt(str(item["question"]), bundle)
                keep(
                    {"id": f"ask:{item['id']}", "purpose": purpose, "ticker": ticker}
                    | {"period_end": period, "verdict_period": period, "require_case": False}
                    | {"prompt": asked, "artifact_id": None}
                )
            continue
        if purpose == "portfolio":
            for item in [i for i in ask_items if str(i.get("ticker", "")).upper() == ask.PORTFOLIO][
                :per_purpose
            ]:
                ev, _, _ = ask.portfolio.evidence(store, on=dt.date.today())
                ev = ask.short_book(ev)
                ev["tenets"] = tenets.anchor(store)
                if ev.get("as_of") is None:
                    continue
                asked = ask.prompt(str(item["question"]), ev, (), "portfolio", 0)
                keep(
                    {
                        "id": f"portfolio:{item['id']}",
                        "purpose": purpose,
                        "ticker": ask.PORTFOLIO,
                        "period_end": ev["as_of"],
                        "prompt": asked,
                    }
                )
            continue
        if purpose == "decision_clarity":
            loaded_golden: object = json.loads(decisions.GOLDEN.read_text("utf-8"))
            spec = cast(dict[str, Any], loaded_golden) if isinstance(loaded_golden, dict) else {}
            for item in [
                c for c in cast(list[dict[str, Any]], spec.get("cases") or []) if c.get("notes")
            ][:per_purpose]:
                ctx = cast(dict[str, Any], item["context"])
                keep(
                    {
                        "id": f"decision_clarity:{item['id']}",
                        "purpose": purpose,
                        "ticker": str(ctx["ticker"]).upper(),
                        "period_end": str(ctx["decided_on"]),
                        "context": ctx,
                        "notes": str(item["notes"]),
                        "expect": item.get("expect") or {},
                    }
                )
            continue
        if purpose == "tenet_distill":
            rec = decisions.evidence(store, dt.date.today().isoformat())
            rows_d = cast(list[dict[str, Any]], rec.get("decisions") or [])
            if rows_d:
                waiting = [
                    {
                        "scope": json.loads(r["detail_json"] or "{}").get("scope"),
                        "tenet": str(r["body"]),
                    }
                    for r in tenets.rows(store, "proposed")
                ]
                ev = {"tenets": tenets.anchor(store), "proposed": waiting, "process": rec}
                asked = (
                    f"<skill>\n{loop.skill('distill')}\n</skill>\n\n<evidence>\n"
                    f"{json.dumps(ev, indent=1)}\n</evidence>\n\nReturn only the JSON array."
                )
                keep(
                    {
                        "id": f"tenet_distill:{dt.date.today().isoformat()}",
                        "purpose": purpose,
                        "ticker": "TENETS",
                        "period_end": dt.date.today().isoformat(),
                        "decision_ids": [int(d["id"]) for d in rows_d],
                        "scored_text": json.dumps(rec),
                        "prompt": asked,
                    }
                )
            continue
        if purpose == "commitments":
            picked = 0
            for ticker in _tickers(store):
                issuer_id = store.issuer_id(ticker)
                if issuer_id is None:
                    continue
                for period in sorted(loop.due_periods(store, ticker, "2020-01-01"), reverse=True):
                    if picked >= per_purpose:
                        break
                    texts = commitments._texts(store, issuer_id, period)  # pyright: ignore[reportPrivateUsage]
                    if not texts:
                        continue
                    keys = commitments._material(store, issuer_id, thesis.DEFAULT_ROOT)  # pyright: ignore[reportPrivateUsage]
                    ends, year_end_month = commitments._calendar(store, issuer_id)  # pyright: ignore[reportPrivateUsage]
                    members = sorted(commitments.parts(store, issuer_id))
                    keep(
                        {
                            "id": f"commitments:{ticker}:{period}",
                            "purpose": purpose,
                            "ticker": ticker,
                            "period_end": period,
                            "passages": _dump_passages(texts),
                            "keys": keys,
                            "ends": ends,
                            "year_end_month": year_end_month,
                            "members": members,
                            "prompt": commitments.prompt(
                                ticker, period, sorted(keys), texts, ends, year_end_month
                            ),
                        }
                    )
                    picked += 1
                    break
            continue
        if purpose == "call_kpis":
            picked = 0
            for ticker in _tickers(store):
                issuer_id = store.issuer_id(ticker)
                wanted = call_kpis.specs(ticker)
                if issuer_id is None or not wanted:
                    continue
                for doc in call_kpis.transcripts(store, issuer_id, 2):
                    if picked >= per_purpose:
                        break
                    end = facts_end(store, issuer_id, str(doc["period_end"])[:10])
                    texts = [
                        p
                        for p in passages.document(store, int(doc["id"]))
                        if any(
                            term.lower() in p.text.lower() for s in wanted for term in s["terms"]
                        )
                    ]
                    if not texts:
                        continue
                    keep(
                        {
                            "id": f"call_kpis:{ticker}:{end}",
                            "purpose": purpose,
                            "ticker": ticker,
                            "period_end": end,
                            "document_id": int(doc["id"]),
                            "wanted": wanted,
                            "passages": _dump_passages(texts),
                            "prompt": call_kpis.prompt(ticker, end, wanted, texts),
                        }
                    )
                    picked += 1
                    break
            continue
        if purpose == "deck_notes":
            picked = 0
            for ticker in _tickers(store):
                issuer_id = store.issuer_id(ticker)
                if issuer_id is None:
                    continue
                for period in sorted(loop.due_periods(store, ticker, "2020-01-01"), reverse=True):
                    if picked >= per_purpose:
                        break
                    docs = store.period_documents(issuer_id, period)
                    decks = [
                        d
                        for d in docs
                        if d["kind"] in deck_notes.DECK_KINDS and d["bytes_status"] == "copied"
                    ]
                    call_text, rel_text = deck_notes._sources(store, issuer_id, period)  # pyright: ignore[reportPrivateUsage]
                    if not decks or not call_text or not rel_text:
                        continue
                    deck = decks[-1]
                    cid = f"deck_notes:{ticker}:{period}"
                    pdf_name = re.sub(r"[^A-Za-z0-9_.-]", "_", cid) + ".pdf"
                    (folder / pdf_name).write_bytes(store.blob(str(deck["sha256"])).read_bytes())
                    keep(
                        {
                            "id": cid,
                            "purpose": purpose,
                            "ticker": ticker,
                            "period_end": period,
                            "call": call_text,
                            "release": rel_text,
                            "pdf_path": pdf_name,
                            "prompt": deck_notes.prompt(ticker, period, call_text, rel_text),
                        }
                    )
                    picked += 1
                    break
            continue
        if purpose == "tone":
            picked = 0
            for ticker in _tickers(store):
                issuer_id = store.issuer_id(ticker)
                if issuer_id is None:
                    continue
                for period, rows in sorted(
                    sweep.calls_held(store, issuer_id).items(), reverse=True
                ):
                    if picked >= per_purpose:
                        break
                    said = sweep.answers(rows)
                    if not said:
                        continue
                    turns = {
                        name: [{"id": int(r["id"]), "text": str(r["text"])} for r in rows_t]
                        for name, rows_t in sweep.answer_rows(rows).items()
                    }
                    keep(
                        {
                            "id": f"tone:{ticker}:{period}",
                            "purpose": purpose,
                            "ticker": ticker,
                            "period_end": period,
                            "said": {k: [v[0], v[1]] for k, v in said.items()},
                            "turns": turns,
                            "prompt": sweep.tone_prompt(ticker, period, said),
                        }
                    )
                    picked += 1
                    break
            continue
        if purpose == "dcf":
            picked = 0
            on = dt.date.today().isoformat()
            for ticker in _tickers(store):
                if picked >= per_purpose:
                    break
                base = dcf.latest(store, ticker)
                if base is None:
                    continue
                detail = json.loads(base["detail_json"] or "{}")
                if not dcf_assume.covers(str(detail.get("engine") or "")):
                    continue
                inputs = cast(dict[str, Any], detail["inputs"])
                source = cast(dict[str, Any], detail.get("source") or {})
                engine = str(detail["engine"])
                spec = None if engine == "fcff" else dcf_assume._spec(ticker, engine, inputs)  # pyright: ignore[reportPrivateUsage]
                end = dcf_assume.dcf_history.first_forecast_end(inputs, on)
                ev = dcf_assume._evidence(store, ticker, end, on, inputs)  # pyright: ignore[reportPrivateUsage]
                cash_changes, cash_reasons, cash_ff = dcf_assume.refresh_cash_changes(
                    store, ticker, inputs, source, dcf.owned(source), on, engine=engine
                )
                ctx_inputs = (
                    {**inputs, "cash_m": float(cash_changes["cash_m"])}
                    if "cash_m" in cash_changes
                    else inputs
                )
                ctx_source: dict[str, Any] = (
                    {
                        **source,
                        "from_facts": {
                            **cast(dict[str, Any], source.get("from_facts") or {}),
                            **cash_ff,
                        },
                        "reasons": {
                            **cast(dict[str, Any], source.get("reasons") or {}),
                            **cash_reasons,
                        },
                    }
                    if cash_changes
                    else source
                )
                text = dcf_assume.context(
                    store,
                    ticker,
                    ctx_inputs,
                    on=on,
                    spec=spec,
                    source=ctx_source,
                    engine=engine,
                    evidence=ev,
                    equity_m=dcf_assume._number(detail["outputs"].get("equity_value_m")),  # pyright: ignore[reportPrivateUsage]
                )
                asked = (
                    dcf_assume.prompt(
                        ticker,
                        text,
                        dcf.segments(inputs),
                        gaap=inputs.get("margin_basis") == "gaap",
                    )
                    if spec is None
                    else dcf_assume.driver_prompt(ticker, text, engine, spec)
                )
                keep(
                    {
                        "id": f"dcf:{ticker}:{on}",
                        "purpose": purpose,
                        "ticker": ticker,
                        "period_end": on,
                        "on": on,
                        "prompt": asked,
                    }
                )
                picked += 1
            continue
        saved = [
            (str(a["created_at"]), t, str(a["period_end"])[:10], int(a["id"]))
            for t in _tickers(store)
            if (issuer_id := store.issuer_id(t)) is not None
            for a in store.artifacts_for(issuer_id, KINDS[purpose])
        ]
        for created, ticker, period, artifact_id in sorted(saved, reverse=True)[:per_purpose]:
            got = case_prompt(store, purpose, ticker, period, dt.date.fromisoformat(created[:10]))
            if got is not None:
                keep(
                    {"id": f"{purpose}:{ticker}:{period}", "purpose": purpose, "ticker": ticker}
                    | {"period_end": period, "verdict_period": got[1], "require_case": True}
                    | {"prompt": got[0], "artifact_id": artifact_id}
                )
    return made


def facts_end(store: KernelStore, issuer_id: int, end: str) -> str:
    from kernel import facts

    return facts.fact_end(store, issuer_id, end)


def load(folder: Path, purposes: Sequence[str] = ()) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for path in sorted(folder.glob("*.json")):
        loaded: object = json.loads(path.read_text("utf-8"))
        if isinstance(loaded, dict) and (not purposes or loaded.get("purpose") in purposes):
            row = cast(dict[str, Any], loaded)
            if "pdf_path" in row and not Path(str(row["pdf_path"])).is_absolute():
                row["pdf_path"] = str(folder / str(row["pdf_path"]))
            cases.append(row)
    return cases


def apply_prompt(prompt_text: str, override: str) -> str:
    """Substitute the ``<skill>`` body in ``prompt_text`` with ``override`` (frontmatter dropped)."""
    if not _SKILL_BLOCK.search(prompt_text):
        raise ValueError("case prompt has no <skill> block for --prompt override")
    body = loop.strip_frontmatter(override)
    return _SKILL_BLOCK.sub(lambda _: f"<skill>\n{body}\n</skill>", prompt_text, count=1)


def hide_instructions(task_text: str) -> str:
    """Strip ``<skill>`` instructions so a blind judge cannot favor the incumbent prompt."""
    if _SKILL_BLOCK.search(task_text):
        return _SKILL_BLOCK.sub(
            "<skill>\n[instructions hidden during prompt comparison]\n</skill>", task_text, count=1
        )
    for tag in ("<evidence>", "<question>", "<metrics>", "<passages>", "<answers>", "<call>"):
        at = task_text.find(tag)
        if at != -1:
            return task_text[at:]
    return task_text


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- run


def _settled(
    store: KernelStore, case: Mapping[str, Any], body: str
) -> tuple[str, list[artifacts.GateFailure]]:
    """``artifacts.settled`` for this case's issuer, thesis and verdict quarter: as
    ``artifacts.save`` runs it, or as Ask does, which takes no marked estimate."""
    ticker = str(case["ticker"])
    owner = thesis.get(ticker)
    issuer_id = store.issuer_id(ticker)
    judged = str(case.get("verdict_period") or case["period_end"])
    verdicts, unported, reported = dict[str, str](), set[str](), None
    if issuer_id is not None:
        verdicts, unported = artifacts.stored_verdicts(store, issuer_id, judged, owner)
        if case.get("purpose") != "ask":
            reported = artifacts.Reported(judged, store.fiscal_year_end_month(issuer_id))
    body, failures, _ = artifacts.settled(
        store,
        body,
        owner,
        verdicts,
        unported,
        require_case=bool(case.get("require_case")),
        reported=reported,
        issuer_id=issuer_id,
    )
    return body, failures


def gate(store: KernelStore, case: Mapping[str, Any], body: str) -> list[artifacts.GateFailure]:
    """Why the production gate refuses a body for this case; empty when it does not."""
    return _settled(store, case, body)[1]


def write(
    store: KernelStore,
    case: Mapping[str, Any],
    model: str,
    complete: Complete,
    *,
    prompt_override: str | None = None,
) -> Written:
    """One contestant on one case: a draft and, while the gate refuses it, the revisions
    production gives: up to ``loop.REVISIONS`` for a readout, those of ``research.last_attempt``
    for a memo, one for any other purpose. The last attempt is judged as it would be
    saved. A pause (``llm.deferrable``) is raised. A draft from the plan's fallback model is an
    error: it says nothing about the contestant."""
    purpose = str(case.get("purpose"))
    if purpose in DCF_PURPOSES:
        return _write_dcf(store, case, model, complete, prompt_override=prompt_override)
    base_prompt = (
        apply_prompt(str(case["prompt"]), prompt_override)
        if prompt_override is not None
        else str(case["prompt"])
    )
    revisions = {"readout": loop.REVISIONS, "research": research.REVISIONS}.get(purpose, 1)
    out = Written()
    asked = base_prompt
    for attempt in range(revisions + 1):
        try:
            done = complete(asked, model, str(case["ticker"]))
        except llm.LLMError as error:
            if llm.deferrable(error):
                raise
            out.error = error.reason
            out.cost_usd += error.cost_usd or 0.0  # a metered empty answer still cost this
            out.input_tokens += error.input_tokens or 0
            out.output_tokens += error.output_tokens or 0
            return out
        out.calls += 1
        out.elapsed_ms += done.elapsed_ms
        out.cost_usd += done.cost_usd or 0.0
        out.input_tokens += done.input_tokens or 0
        out.output_tokens += done.output_tokens or 0
        if done.fallback_from:
            out.error = "model_unavailable"
            return out
        out.body, failures = _settled(store, case, llm.strip_fences(done.text))
        out.refused = bool(failures)
        if not failures or attempt == revisions:
            return out
        if purpose == "research" and research.last_attempt(attempt, failures):
            return out
        asked = loop.revision(out.body, failures, base_prompt, store=store)
    return out


def _write_dcf(
    store: KernelStore,
    case: Mapping[str, Any],
    model: str,
    complete: Complete,
    *,
    prompt_override: str | None = None,
) -> Written:
    out = Written()
    ticker = str(case["ticker"])
    on = str(case.get("on") or case.get("period_end") or dt.date.today().isoformat())

    def call_one(prompt_text: str) -> llm.Completion:
        asked = (
            apply_prompt(prompt_text, prompt_override)
            if prompt_override is not None
            else prompt_text
        )
        done = complete(asked, model, ticker)
        out.calls += 1
        out.elapsed_ms += done.elapsed_ms
        out.cost_usd += done.cost_usd or 0.0
        out.input_tokens += done.input_tokens or 0
        out.output_tokens += done.output_tokens or 0
        if done.fallback_from:
            raise llm.LLMError("model_unavailable", model=model)
        return done

    try:
        proposal = dcf_assume.propose(
            store, ticker, on=on, complete=call_one, review=False, record_calls=False
        )
    except llm.LLMError as error:
        if llm.deferrable(error):
            raise
        out.error = error.reason
        return out
    except dcf.DcfError as error:
        if error.args and "assumption pass failed:" in str(error.args[0]):
            out.error = str(error.args[0]).split(":", 1)[-1].strip()
            return out
        out.refused = True
        out.body = f"DCF proposal error: {error}"
        return out
    withheld = cast(dict[str, Any], proposal.get("withheld") or {})
    record_issues = cast(list[str], proposal.get("record_issues") or [])
    out.refused = bool(withheld or record_issues)
    out.body = json.dumps(
        {
            "changes": proposal.get("changes"),
            "why": proposal.get("why"),
            "prose": proposal.get("prose"),
            "conflicts": proposal.get("conflicts"),
            "withheld": withheld,
            "record_issues": record_issues,
        },
        indent=1,
        default=str,
    )
    return out


def _judge(
    case: Mapping[str, Any],
    first: str,
    second: str,
    model: str,
    complete: Complete,
    tally: Tally,
    *,
    hide_task_instructions: bool = False,
) -> str | None:
    """``A``, ``B`` or ``tie`` from one brand-blind judgment; ``None`` when the judge fails. A
    pause (``llm.deferrable``) is raised. A verdict has one judge, the model that answered first
    (the fallback, when the plan does not include ``model``): another one's answer is a failure."""
    task = str(case["prompt"])
    if hide_task_instructions:
        task = hide_instructions(task)
    asked = (
        f"<skill>\n{loop.skill('eval-judge')}\n</skill>\n\n<task>\n{task[:TASK_CHARS]}"
        f"\n</task>\n\n<response_a>\n{first}\n</response_a>\n\n<response_b>\n{second}\n"
        "</response_b>\n\nReturn only the JSON object."
    )
    try:
        done = complete(asked, model, str(case["ticker"]))
        tally.judged_by = tally.judged_by or done.model
        if done.model != tally.judged_by:
            return None
    except llm.LLMError as error:
        if llm.deferrable(error):
            raise
        return None
    winner = (parse_json(done.text) or {}).get("winner")
    return winner if winner in {"A", "B", "tie"} else None


def _score(tally: Tally, order: str, winner: str) -> None:
    """``winner`` is candidate, incumbent or tie."""
    tally.orders[order][{"candidate": 0, "incumbent": 1, "tie": 2}[winner]] += 1


def contest(
    store: KernelStore,
    cases: Sequence[Mapping[str, Any]],
    *,
    incumbent: str,
    candidate: str,
    judge: str,
    complete: Complete,
    candidate_prompt: str | None = None,
) -> Tally:
    tally = Tally()
    hide = candidate_prompt is not None
    for case in cases:
        tally.attempted += 1
        inc = write(store, case, incumbent, complete)
        cand = write(store, case, candidate, complete, prompt_override=candidate_prompt)
        for side, got in (("incumbent", inc), ("candidate", cand)):
            spent = tally.spend[side]
            for i, used in enumerate(
                (got.calls, got.elapsed_ms, got.cost_usd, got.input_tokens, got.output_tokens)
            ):
                spent[i] += used
        row: dict[str, Any] = {"id": case["id"], "prompt_sha256": case.get("prompt_sha256")}
        if inc.error or cand.error:
            tally.incumbent_errors += bool(inc.error)
            tally.candidate_errors += bool(cand.error)
            tally.cases.append(row | {"result": "error", "errors": [inc.error, cand.error]})
            continue
        if inc.refused and cand.refused:
            tally.both_refused += 1
            tally.cases.append(row | {"result": "both_refused"})
            continue
        if inc.refused or cand.refused:  # the gate decides: no judge call
            tally.candidate_refused += cand.refused
            tally.incumbent_refused += inc.refused
            winner = "incumbent" if cand.refused else "candidate"
            for order in ("ab", "ba"):
                _score(tally, order, winner)
            tally.judged += 1
            tally.agreed += 1
            tally.cases.append(row | {"result": f"gate:{winner}"})
            continue
        ab = _judge(
            case, inc.body, cand.body, judge, complete, tally, hide_task_instructions=hide
        )  # A = incumbent
        ba = _judge(
            case, cand.body, inc.body, judge, complete, tally, hide_task_instructions=hide
        )  # A = candidate
        tally.judgments += 2
        tally.judge_errors += (ab is None) + (ba is None)
        if ab is None or ba is None:
            tally.cases.append(row | {"result": "judge_error"})
            continue
        mapped = {
            "ab": {"A": "incumbent", "B": "candidate"}.get(ab, "tie"),
            "ba": {"A": "candidate", "B": "incumbent"}.get(ba, "tie"),
        }
        for order, winner in mapped.items():
            _score(tally, order, winner)
        tally.judged += 1
        tally.agreed += mapped["ab"] == mapped["ba"]
        tally.cases.append(row | {"result": f"{mapped['ab']}/{mapped['ba']}"})
    return tally


def _add_spend(tally: Tally, side: str, done: llm.Completion) -> None:
    spent = tally.spend[side]
    spent[0] += 1
    spent[1] += done.elapsed_ms
    spent[2] += done.cost_usd or 0.0
    spent[3] += done.input_tokens or 0.0
    spent[4] += done.output_tokens or 0.0


def _read_one(
    case: Mapping[str, Any],
    model: str,
    complete: Complete,
    complete_pdf: PdfComplete | None,
    *,
    template: str | None = None,
) -> tuple[dict[str, Any], list[llm.Completion]]:
    purpose = str(case["purpose"])
    ticker = str(case["ticker"])
    period = str(case["period_end"])
    calls: list[llm.Completion] = []

    def text_writer(prompt_text: str) -> str:
        done = complete(prompt_text, model, ticker)
        calls.append(done)
        if done.fallback_from:
            raise llm.LLMError("model_unavailable", model=model)
        return artifacts.Written(llm.strip_fences(done.text), done.model)

    if purpose == "commitments":
        texts = _load_passages(cast(Sequence[Mapping[str, Any]], case["passages"]))
        keys = cast(dict[str, str | None], case["keys"])
        admitted, detail = commitments.read(
            ticker,
            period,
            texts,
            keys,
            text_writer,
            ends=cast(Sequence[str], case.get("ends") or ()),
            year_end_month=int(case.get("year_end_month") or 12),
            members=cast(Sequence[str], case.get("members") or ()),
            model=model,
            template=template,
        )
        items_set = {
            (c["metric"], c["target"], c["span"], c["basis"], c["low"], c["high"]) for c in admitted
        }
        rej = sum(int(v) for v in cast(dict[str, int], detail.get("rejected") or {}).values())
        return (
            {
                "parse_failed": detail.get("status") == "parse_failed",
                "admitted": len(admitted),
                "rejected": rej,
                "rejected_by": detail.get("rejected") or {},
                "items": items_set,
            },
            calls,
        )
    if purpose == "call_kpis":
        texts = _load_passages(cast(Sequence[Mapping[str, Any]], case["passages"]))
        wanted = cast(Sequence[Mapping[str, Any]], case["wanted"])
        admitted_map, detail = call_kpis.read(
            ticker, period, wanted, texts, text_writer, model=model, template=template
        )
        items_set = {(m, v["value"], v["kind"]) for m, v in admitted_map.items()}
        rej = sum(int(v) for v in cast(dict[str, int], detail.get("rejected") or {}).values())
        return (
            {
                "parse_failed": detail.get("status") == "parse_failed",
                "admitted": len(admitted_map),
                "rejected": rej,
                "rejected_by": detail.get("rejected") or {},
                "items": items_set,
            },
            calls,
        )
    if purpose == "tone":
        raw_said = cast(dict[str, list[Any]], case["said"])
        said = {k: (str(v[0]), int(v[1])) for k, v in raw_said.items()}
        turns = cast(dict[str, list[Any]], case["turns"])
        kept, detail = sweep.read_tone(
            ticker, period, said, turns, text_writer, model=model, template=template
        )
        return (
            {
                "parse_failed": not kept and detail.get("returned", 0) == 0,
                "admitted": len(kept),
                "rejected": int(detail.get("rejected") or 0),
                "quotes_located": int(detail.get("quotes_located") or 0),
                "scores": {k: float(v["score"]) for k, v in kept.items()},
                "items": set(kept),
            },
            calls,
        )
    if complete_pdf is None:
        raise ValueError("deck_notes requires complete_pdf")
    pdf_bytes = Path(str(case["pdf_path"])).read_bytes()

    def pdf_writer(prompt_text: str, t: str, docs: Sequence[bytes]) -> str:
        done = complete_pdf(prompt_text, model, t, docs)
        calls.append(done)
        if done.fallback_from:
            raise llm.LLMError("model_unavailable", model=model)
        return artifacts.Written(llm.strip_fences(done.text), done.model)

    try:
        kept_items, counts = deck_notes.items(
            ticker,
            period,
            pdf_bytes,
            str(case.get("call") or ""),
            str(case.get("release") or ""),
            pdf_writer,
            template=template,
        )
    except llm.LLMError as error:
        if error.reason != "bad_output":
            raise
        return (
            {
                "parse_failed": True,
                "admitted": 0,
                "rejected": 0,
                "rejected_by": {},
                "items": set(),
            },
            calls,
        )
    rej = sum(int(v) for v in cast(dict[str, int], counts.get("rejected") or {}).values())
    return (
        {
            "parse_failed": False,
            "admitted": len(kept_items),
            "rejected": rej,
            "rejected_by": counts.get("rejected") or {},
            "items": {(i.page, i.kind, i.title.lower()) for i in kept_items},
        },
        calls,
    )


def contest_reading(
    cases: Sequence[Mapping[str, Any]],
    *,
    incumbent: str,
    candidate: str,
    complete: Complete,
    complete_pdf: PdfComplete | None = None,
    candidate_prompt: str | None = None,
) -> tuple[Tally, dict[str, Any]]:
    tally = Tally()
    summary: dict[str, Any] = {
        "admitted_incumbent": 0,
        "admitted_candidate": 0,
        "rejected_incumbent": 0,
        "rejected_candidate": 0,
        "parse_failed_incumbent": 0,
        "parse_failed_candidate": 0,
        "overlap": 0,
    }
    deltas: list[float] = []
    for case in cases:
        tally.attempted += 1
        row: dict[str, Any] = {"id": case["id"], "prompt_sha256": case.get("prompt_sha256")}
        try:
            inc, inc_calls = _read_one(case, incumbent, complete, complete_pdf)
        except llm.LLMError as error:
            if llm.deferrable(error):
                raise
            tally.incumbent_errors += 1
            tally.cases.append(row | {"result": "error", "errors": [error.reason, None]})
            continue
        for d in inc_calls:
            _add_spend(tally, "incumbent", d)
        try:
            cand, cand_calls = _read_one(
                case, candidate, complete, complete_pdf, template=candidate_prompt
            )
        except llm.LLMError as error:
            if llm.deferrable(error):
                raise
            tally.candidate_errors += 1
            tally.cases.append(row | {"result": "error", "errors": [None, error.reason]})
            continue
        for d in cand_calls:
            _add_spend(tally, "candidate", d)
        tally.judged += 1
        inc_items, cand_items = set(inc["items"]), set(cand["items"])
        both = len(inc_items & cand_items)
        summary["admitted_incumbent"] += inc["admitted"]
        summary["admitted_candidate"] += cand["admitted"]
        summary["rejected_incumbent"] += inc["rejected"]
        summary["rejected_candidate"] += cand["rejected"]
        summary["parse_failed_incumbent"] += int(bool(inc["parse_failed"]))
        summary["parse_failed_candidate"] += int(bool(cand["parse_failed"]))
        summary["overlap"] += both
        if "scores" in inc and "scores" in cand:
            inc_s = cast(dict[str, float], inc["scores"])
            cand_s = cast(dict[str, float], cand["scores"])
            deltas += [abs(inc_s[k] - cand_s[k]) for k in inc_s.keys() & cand_s.keys()]
        tally.cases.append(
            row
            | {
                "result": "deterministic",
                "incumbent": {k: v for k, v in inc.items() if k not in {"items", "scores"}},
                "candidate": {k: v for k, v in cand.items() if k not in {"items", "scores"}},
                "overlap": both,
            }
        )
    if deltas:
        summary["mean_abs_score_delta"] = round(sum(deltas) / len(deltas), 3)
    return tally, summary


def decide_reading(
    tally: Tally, summary: Mapping[str, Any], *, min_n: int = MIN_N
) -> tuple[str, str, str]:
    if tally.attempted == 0:
        return HOLD, "no_cases", "no cases attempted"
    rate = tally.candidate_errors / tally.attempted
    if rate >= ERROR_RATE:
        return HOLD, "candidate_errored", f"candidate transport failed on {rate:.0%} of cases"
    if tally.judged < min_n:
        return HOLD, "insufficient_data", f"only {tally.judged} reading case(s); need {min_n}"
    note = (
        f"admitted {summary['admitted_candidate']} vs {summary['admitted_incumbent']}, "
        f"rejected {summary['rejected_candidate']} vs {summary['rejected_incumbent']}, "
        f"parse_failed {summary['parse_failed_candidate']} vs {summary['parse_failed_incumbent']}"
    )
    if summary["parse_failed_candidate"] > summary["parse_failed_incumbent"]:
        return KEEP, "more_parse_failures", f"deterministic reading check (no judge): {note}"
    if summary["admitted_candidate"] < summary["admitted_incumbent"]:
        return KEEP, "fewer_admitted", f"deterministic reading check (no judge): {note}"
    if summary["rejected_candidate"] <= summary["rejected_incumbent"]:
        return SWITCH, "parity", f"deterministic reading check (no judge): {note}"
    return HOLD, "mixed", f"deterministic reading check (no judge): {note}"


def _check_golden_decision(res: Mapping[str, Any], expect: Mapping[str, Any]) -> bool:
    if "passed" in expect and res.get("passed") != expect["passed"]:
        return False
    score = res.get("score")
    if "min_score" in expect and (score is None or float(score) < float(expect["min_score"])):
        return False
    if "max_score" in expect and (score is None or float(score) > float(expect["max_score"])):
        return False
    scores = cast(dict[str, float], res.get("scores") or {})
    if "falsifiability" in expect and scores.get("falsifiability") != float(
        expect["falsifiability"]
    ):
        return False
    if "max_falsifiability" in expect and scores.get("falsifiability", 9.0) > float(
        expect["max_falsifiability"]
    ):
        return False
    return not (
        "max_coherence" in expect and scores.get("coherence", 9.0) > float(expect["max_coherence"])
    )


def contest_private(
    store: KernelStore,
    cases: Sequence[Mapping[str, Any]],
    *,
    incumbent: str,
    candidate: str,
    complete: Complete,
    candidate_prompt: str | None = None,
) -> tuple[Tally, dict[str, Any]]:
    tally = Tally()
    summary: dict[str, Any] = {"passed_a": 0, "passed_b": 0, "no_judge": True}
    for case in cases:
        tally.attempted += 1
        purpose = str(case["purpose"])
        ticker = str(case["ticker"])
        row: dict[str, Any] = {"id": case["id"], "prompt_sha256": case.get("prompt_sha256")}
        try:
            res_a = _run_private_side(store, case, purpose, ticker, incumbent, complete, None)
        except llm.LLMError as error:
            if llm.deferrable(error):
                raise
            tally.incumbent_errors += 1
            tally.cases.append(row | {"result": "error", "errors": [error.reason, None]})
            continue
        _add_spend(tally, "incumbent", cast(llm.Completion, res_a["done"]))
        try:
            res_b = _run_private_side(
                store, case, purpose, ticker, candidate, complete, candidate_prompt
            )
        except llm.LLMError as error:
            if llm.deferrable(error):
                raise
            tally.candidate_errors += 1
            tally.cases.append(row | {"result": "error", "errors": [None, error.reason]})
            continue
        _add_spend(tally, "candidate", cast(llm.Completion, res_b["done"]))
        tally.judged += 1
        summary["passed_a"] += int(bool(res_a["passed"]))
        summary["passed_b"] += int(bool(res_b["passed"]))
        tally.cases.append(
            row
            | {
                "result": "deterministic",
                "a": {k: v for k, v in res_a.items() if k != "done"},
                "b": {k: v for k, v in res_b.items() if k != "done"},
            }
        )
    return tally, summary


def _run_private_side(
    store: KernelStore,
    case: Mapping[str, Any],
    purpose: str,
    ticker: str,
    model: str,
    complete: Complete,
    override: str | None,
) -> dict[str, Any]:
    if purpose == "decision_clarity":
        ctx = cast(dict[str, Any], case["context"])
        holder: list[llm.Completion] = []

        def grader(prompt_text: str, t: str) -> str:
            done = complete(prompt_text, model, t)
            holder.append(done)
            return done.text

        graded = decisions.grade_text(
            str(case["notes"]),
            ticker=ticker,
            action=str(ctx["action"]),
            decided_on=str(ctx["decided_on"]),
            thesis_then=cast("str | None", ctx.get("thesis_then")),
            size_usd=cast("float | None", ctx.get("size_usd")),
            target_weight_pct=cast("float | None", ctx.get("target_weight_pct")),
            grader=grader,
            rubric_text=override,
        )
        ok = graded.get("status") == "graded" and _check_golden_decision(
            graded, cast(Mapping[str, Any], case.get("expect") or {})
        )
        return {
            "passed": ok,
            "score": graded.get("score"),
            "status": graded.get("status"),
            "done": holder[0],
        }
    base_prompt = str(case["prompt"])
    asked = apply_prompt(base_prompt, override) if override is not None else base_prompt
    done = complete(asked, model, ticker)
    if purpose == "portfolio":
        _, failures, _ = artifacts.settled(
            store,
            llm.strip_fences(done.text),
            None,
            {},
            set(),
            require_case=False,
            issuer_id=None,
        )
        return {"passed": not failures, "failures": len(failures), "done": done}
    # tenet_distill: code grounding checks from tenets.distill
    ids = {int(i) for i in cast(Sequence[int], case.get("decision_ids") or ())}
    scored_text = str(case.get("scored_text") or "")
    valid, refused = 0, 0
    for item in tenets._json_list(done.text):  # pyright: ignore[reportPrivateUsage]
        body, sources = str(item.get("tenet") or "").strip(), item.get("sources")
        cited = [int(s) for s in cast(list[Any], sources)] if isinstance(sources, list) else []
        because = str(item.get("because") or "").strip()
        if (
            body
            and cited
            and set(cited) <= ids
            and because
            and tenets._grounded(because, scored_text)  # pyright: ignore[reportPrivateUsage]
        ):  # pyright: ignore[reportPrivateUsage]
            valid += 1
        else:
            refused += 1
    return {"passed": valid > 0 and refused == 0, "valid": valid, "refused": refused, "done": done}


def decide_private(
    tally: Tally, summary: Mapping[str, Any], *, min_n: int = MIN_N, is_private: bool = True
) -> tuple[str, str, str]:
    suffix = "no judge used (private local-only)" if is_private else "no judge used (deterministic)"
    if tally.attempted == 0:
        return HOLD, "no_cases", f"no cases attempted; {suffix}"
    rate = tally.candidate_errors / tally.attempted
    if rate >= ERROR_RATE:
        return (
            HOLD,
            "candidate_errored",
            f"candidate failed on {rate:.0%} of cases; {suffix}",
        )
    if tally.judged < min_n:
        return (
            HOLD,
            "insufficient_data",
            f"only {tally.judged} owner case(s); need {min_n}; {suffix}",
        )
    note = f"golden/code checks passed {summary['passed_b']} vs {summary['passed_a']}; {suffix}"
    if summary["passed_b"] < summary["passed_a"]:
        return KEEP, "fewer_passed", note
    if summary["passed_b"] >= summary["passed_a"]:
        return SWITCH, "parity", note
    return HOLD, "mixed", note


def decide(tally: Tally, *, min_n: int = MIN_N, parity: float = PARITY) -> tuple[str, str, str]:
    """(recommendation, label, reason). Infrastructure failure never becomes a quality result."""
    if tally.attempted == 0:
        return HOLD, "no_cases", "no cases attempted"
    rate = tally.candidate_errors / tally.attempted
    if rate >= ERROR_RATE:
        return HOLD, "candidate_errored", f"candidate transport failed on {rate:.0%} of cases"
    if tally.judgments and tally.judge_errors / tally.judgments >= ERROR_RATE:
        return HOLD, "judge_degraded", "the judge failed on most judgments; nothing was measured"
    n = tally.judged
    if n < min_n:
        return HOLD, "insufficient_data", f"only {n} judged case(s); need {min_n}"
    if tally.candidate_refused / n >= ERROR_RATE:
        return (
            KEEP,
            "gate_refused",
            f"the gate refused the candidate on {tally.candidate_refused} of {n}",
        )
    if any(o[1] > o[0] for o in tally.orders.values()):
        return KEEP, "incumbent_majority", "a judge order has the incumbent winning more cases"
    rates = [(o[0] + o[2]) / sum(o) for o in tally.orders.values()]
    if all(r >= parity for r in rates) and tally.agreed / n >= AGREEMENT:
        return (
            SWITCH,
            "parity",
            f"parity {min(rates):.0%} in both orders, agreement {tally.agreed / n:.0%}",
        )
    return HOLD, "mixed", f"parity {min(rates):.0%}, agreement {tally.agreed / n:.0%}"


def _default_incumbent(store: KernelStore, purpose: str) -> str:
    if purpose == "deck_notes":
        return llm.FALLBACK_MODEL
    return harness.route(store, KINDS[purpose]).model


def run(
    store: KernelStore,
    cases: Sequence[Mapping[str, Any]],
    *,
    candidate: str | None = None,
    complete: Complete,
    complete_pdf: PdfComplete | None = None,
    candidate_prompt: str | None = None,
    incumbent: str | None = None,
    judge: str | None = None,
    min_n: int = MIN_N,
    parity: float = PARITY,
    note: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate each purpose in the case set and record one verdict row per purpose. Compare two
    models (``candidate``), two prompts on the incumbent (``candidate_prompt``), or both.
    Reading tasks are compared deterministically with no judge; private tasks allow local Ollama
    models and prompt A/B only with deterministic/golden checks and no judge. ``note`` (the
    candidate's price and spend cap) is kept in each verdict's detail. ``judge`` pins the judge;
    ``judge_model_for`` picks it otherwise. A pause queues its purpose and every later one."""
    if candidate is None and candidate_prompt is None:
        raise ValueError("pass candidate and/or candidate_prompt")
    paused: llm.LLMError | None = None
    out: list[dict[str, Any]] = []
    for purpose in sorted({str(c["purpose"]) for c in cases}):
        group = [c for c in cases if c["purpose"] == purpose]
        current = incumbent or _default_incumbent(store, purpose)
        rival = candidate or current
        is_private = harness.route(store, KINDS[purpose]).lane == harness.PRIVATE
        if is_private:
            if not llm.is_ollama(current) or not llm.is_ollama(rival):
                raise ValueError(f"{purpose} is private: only local Ollama models may run it")
            if candidate_prompt is None:
                raise ValueError(f"{purpose} is private: prompt comparison only (pass --prompt)")
            if judge is not None:
                raise ValueError(f"{purpose} is private: cloud judges are forbidden")
        elif candidate_prompt is None and current == rival:
            rival = next(m for f, m in JUDGES.items() if f != family(current))
        mode = (
            "model_and_prompt"
            if candidate_prompt is not None and rival != current
            else "prompt"
            if candidate_prompt is not None
            else "model"
        )
        prompt_meta: dict[str, Any] = {"comparison_mode": mode}
        if candidate_prompt is not None:
            sha_a = harness.instruction_sha(KINDS[purpose])
            if sha_a is not None:
                prompt_meta["prompt_sha256_a"] = sha_a
            prompt_meta["prompt_sha256_b"] = _sha(candidate_prompt)
        started = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        tally = Tally()
        det_summary: dict[str, Any] | None = None
        if purpose in READING:
            judge_detail: dict[str, Any] = {
                "judge": None,
                "judge_independence": NO_JUDGE_DETERMINISTIC,
            }
        elif purpose in OWNER_PURPOSES:
            judge_detail = {
                "judge": None,
                "judge_independence": (NO_JUDGE_PRIVATE if is_private else NO_JUDGE_DETERMINISTIC),
            }
        else:
            chosen = judge_model_for([current, rival], pinned=judge)
            judge_detail = chosen.detail()
        if paused is None:
            try:
                if purpose in READING:
                    tally, det_summary = contest_reading(
                        group,
                        incumbent=current,
                        candidate=rival,
                        complete=complete,
                        complete_pdf=complete_pdf,
                        candidate_prompt=candidate_prompt,
                    )
                elif purpose in OWNER_PURPOSES:
                    tally, det_summary = contest_private(
                        store,
                        group,
                        incumbent=current,
                        candidate=rival,
                        complete=complete,
                        candidate_prompt=candidate_prompt,
                    )
                else:
                    tally = (
                        contest(
                            store,
                            group,
                            incumbent=current,
                            candidate=rival,
                            judge=str(judge_detail["judge"]),
                            complete=complete,
                        )
                        if candidate_prompt is None
                        else contest(
                            store,
                            group,
                            incumbent=current,
                            candidate=rival,
                            judge=str(judge_detail["judge"]),
                            complete=complete,
                            candidate_prompt=candidate_prompt,
                        )
                    )
            except llm.LLMError as error:  # only a pause is raised this far
                paused = error
        if paused is not None:
            sides = {"purpose": purpose, "incumbent": current, "candidate": rival}
            out.append(
                queue(store, JOB, paused, sides | judge_detail | prompt_meta | {"policy": POLICY})
            )
            continue
        if purpose in READING:
            assert det_summary is not None
            rec, label, reason = decide_reading(tally, det_summary, min_n=min_n)
            parity_cases = tally.judged if rec == SWITCH else 0
        elif purpose in OWNER_PURPOSES:
            assert det_summary is not None
            rec, label, reason = decide_private(
                tally, det_summary, min_n=min_n, is_private=is_private
            )
            parity_cases = int(det_summary.get("passed_b") or 0)
        else:
            chosen = judge_model_for([current, rival], pinned=judge)
            judge_detail = chosen.detail(tally.judged_by)
            rec, label, reason = decide(tally, min_n=min_n, parity=parity)
            parity_cases = min(o[0] + o[2] for o in tally.orders.values())
        detail = (
            {
                "purpose": purpose,
                "incumbent": current,
                "candidate": rival,
                **judge_detail,
                **prompt_meta,
                "policy": POLICY,
                "gate": artifacts.GATE_VERSION,
                "case_set_sha256": _sha(
                    "".join(sorted(str(c.get("prompt_sha256")) for c in group))
                ),
                "recommendation": rec,
                "label": label,
                "reason": reason,
                "min_n": min_n,
                "parity_threshold": parity,
                "parity_cases": parity_cases,
            }
            | ({"deterministic": det_summary} if det_summary is not None else {})
            | dict(note or {})
            | {k: v for k, v in vars(tally).items()}
        )
        row = {"job": JOB, "started_at": started, "status": "ok", "reason_code": rec}
        run_id = record(store, row, detail)
        out.append({"run_id": run_id, "purpose": purpose, "recommendation": rec, "reason": reason})
    return out


# --------------------------------------------------------------------------- status


def wilson_lower_bound(successes: int, n: int, z: float = 1.96) -> float:
    if n == 0:
        return 0.0
    p = successes / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    return center - z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / denom


def status(store: KernelStore) -> list[dict[str, Any]]:
    """Per (purpose, candidate): the verdict history (newest first) and promotion readiness."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in reversed(store.runs(JOB)):
        if row["status"] == QUEUED:
            continue  # a pause measured nothing
        detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
        if detail.get("comparison_mode") in {"prompt", "model_and_prompt"}:
            continue  # prompt comparisons never count toward a model-switch streak
        purpose_name = str(detail.get("purpose"))
        current = (
            _default_incumbent(store, purpose_name)
            if purpose_name in KINDS
            else harness.route(store, "").model
        )
        if detail.get("incumbent") != current or detail.get("policy") != POLICY:
            continue  # evidence for another incumbent or policy is not comparable
        detail["run_id"] = int(row["id"])
        groups.setdefault((str(detail["purpose"]), str(detail["candidate"])), []).append(detail)
    out: list[dict[str, Any]] = []
    for (purpose, candidate), rows in sorted(groups.items()):
        streak: list[dict[str, Any]] = []
        for row in rows:
            if row["recommendation"] == SWITCH:
                streak.append(row)
            elif row["label"] not in NEUTRAL:
                break
        wins = sum(int(r["parity_cases"]) for r in streak)
        n = sum(int(r["judged"]) for r in streak)
        lower = wilson_lower_bound(wins, n)
        out.append(
            {
                "purpose": purpose,
                "candidate": candidate,
                "incumbent": rows[0]["incumbent"],
                "verdicts": [(r["run_id"], r["recommendation"], r["label"]) for r in rows[:6]],
                "switch_streak": len(streak),
                "pooled_parity_lower_bound": round(lower, 3),
                "ready": len(streak) >= STREAK and lower >= WILSON_LB,
            }
        )
    return out
