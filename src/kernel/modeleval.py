"""``kernel eval``: the owner's model-eval procedure (``directives/model_eval_loop.md``) for the
kernel's LLM purposes: readout, prebrief, research, ask and the lenses.

- ``capture`` freezes the case set: for each purpose, the evidence of its newest saved artifacts
  rebuilt into the exact writer prompt (Ask: questions from an Ask set), one JSON file per case
  in a folder outside the repository (the prompts hold owner data).
- ``run`` has the incumbent and the candidate write every case from the same prompt, with the
  gate-driven revisions production gives: up to two for a readout (``loop.REVISIONS``), one for
  every other purpose, and a second for a research memo that still has a wrong currency label
  (``research.last_attempt``). The last attempt has such a label corrected in code, as a saved
  one has. The gate comes first: a refused body is a deterministic loss, judged by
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
  owner changes the pin in ``llm.py``.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple, cast

from kernel import artifacts, ask, lenses, llm, loop, prebrief, research, thesis
from kernel.store import KernelStore

JOB = "model_eval"
POLICY = "kernel-eval@2"  # 2: materiality in eval-judge rubric
KINDS = {
    "readout": loop.KIND,
    "prebrief": prebrief.KIND,
    "research": research.KIND,
    "ask": "ask",
    **{kind: kind for kind in lenses.KINDS},
}
SWITCH, KEEP, HOLD = "SWITCH_DOWN", "KEEP_INCUMBENT", "HOLD"
NEUTRAL = {"no_cases", "candidate_errored", "judge_degraded", "insufficient_data"}
MIN_N, PARITY, AGREEMENT, ERROR_RATE = 4, 0.8, 0.6, 0.5
STREAK, WILSON_LB = 3, 0.70
QUEUED = "queued"
JUDGES = {"gemini": llm.AGY_MODEL, "claude": "claude-opus-5-6"}  # families the kernel can call
ORDER = ("gemini", "claude", "codex")  # the fleet's order, when no policy file gives one
DISABLED = ("codex",)
CROSS, NO_THIRD, PINNED_SAME, STAND_IN = (
    "cross_family",
    "same_family_no_third_backend",
    "same_family_pinned",
    "same_family_stand_in",
)
STAND_IN_JUDGE = "claude-fable-5-1"  # judged the report grades of 2026-12-27 and 2026-12-28
TASK_CHARS = 30_000  # the judge sees the head of the task prompt
Complete = Callable[[str, str, str], llm.Completion]  # (prompt, model, ticker); raises LLMError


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


# --------------------------------------------------------------------------- the judge


class Judge(NamedTuple):
    model: str
    family: str
    independence: str  # CROSS, NO_THIRD, PINNED_SAME or STAND_IN

    def detail(self, answered: str | None = None) -> dict[str, str]:
        """What a stored result says about its judge. ``answered`` is the model that judged: when
        it is the plan's fallback, ``judge_fallback_from`` is the one asked for."""
        said = {
            "judge": answered or self.model,
            "judge_family": self.family,
            "judge_independence": self.independence,
        }
        return said if said["judge"] == self.model else said | {"judge_fallback_from": self.model}


def family(model: str) -> str:
    """``claude``, ``gemini`` or ``codex`` (OpenAI's); another model's family is its first word."""
    name = model.rpartition("/")[2].lower()
    return "codex" if re.match(r"gpt|codex|o\d", name) else name.partition("-")[0]


def _routing(path: Path | None) -> tuple[list[str], set[str]]:
    """The fleet policy's provider order and the backends it disables. An absent or unreadable
    policy, or one without these lists, gives the built-in ones."""
    home = os.environ.get("AGENT_INSTRUCTIONS_HOME", "").strip()
    if path is None and home:
        path = Path(home).expanduser() / "config" / "llm_routing_policy.json"
    try:
        loaded: object = json.loads(path.read_text("utf-8")) if path else {}
    except (OSError, ValueError):
        loaded = {}
    policy = cast(dict[str, Any], loaded) if isinstance(loaded, dict) else {}
    first, disabled = policy.get("preferred_provider_order"), policy.get("disabled_backends")
    order = [str(f) for f in cast(list[object], first)] if isinstance(first, list) else []
    off = cast(list[object], disabled) if isinstance(disabled, list) else DISABLED
    return list(dict.fromkeys([*order, *ORDER])), {str(f) for f in off}


def judge_model_for(
    contestants: Sequence[str], *, pinned: str | None = None, policy_path: Path | None = None
) -> Judge:
    """The judge of what ``contestants`` wrote: ``pinned`` when given, else the first enabled
    family in the fleet's order that wrote none of it. The kernel has no Codex transport, so a
    contest of Claude against Gemini has no independent judge. The first contestant's family
    then judges, and the result says so: in a model comparison that is the incumbent's, whose
    bias can only delay a switch."""
    wrote = [family(m) for m in contestants]
    if pinned:
        model = llm.agy_model(pinned) if llm.is_gemini(pinned) else pinned
        return Judge(model, family(model), PINNED_SAME if family(model) in wrote else CROSS)
    order, off = _routing(policy_path)
    usable = [f for f in order if f in JUDGES and f not in off] or ["claude"]
    for name in usable:
        if name not in wrote:
            return Judge(JUDGES[name], name, CROSS)
    name = next((f for f in wrote if f in usable), usable[0])
    return Judge(JUDGES[name], name, NO_THIRD)


def stand_in(judge: Judge, writer: str) -> Judge | None:
    """The Claude judge of what Claude wrote while ``judge``, the independent one, cannot answer:
    never the model that wrote it, and named as no independent judge. None when ``judge`` is
    itself no independent judge, or is Claude."""
    if judge.independence != CROSS or judge.family == "claude" or family(writer) != "claude":
        return None
    model = STAND_IN_JUDGE if writer != STAND_IN_JUDGE else JUDGES["claude"]
    return Judge(model, "claude", STAND_IN)


def queue(
    store: KernelStore, job: str, error: llm.LLMError, detail: Mapping[str, Any]
) -> dict[str, Any]:
    """Record an eval that stopped at a pause (``llm.deferrable``) as a ``queued`` run."""
    result = {
        "status": QUEUED,
        "reason": error.reason,
        "next": "queued_for_next_pass",
        "waiting_on": {"model": error.model, "transport": error.transport},
    } | dict(detail)
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    own = not store.in_transaction
    if own:
        store.begin()
    run_id = store.insert_one(
        "runs",
        {
            "job": job,
            "started_at": stamp,
            "ended_at": stamp,
            "status": QUEUED,
            "reason_code": error.reason,
            "detail_json": json.dumps(result, sort_keys=True, default=str),
        },
    )
    if own:
        store.commit()
    return result | {"run_id": run_id}


# --------------------------------------------------------------------------- capture


def _tickers(store: KernelStore) -> list[str]:
    names = set(store.portfolio_tickers())
    for name in ("evaluation", "watchlist"):
        names |= {str(r["ticker"]) for r in store.owner_list(name)}
    return sorted(names)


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
        case |= {"captured_at": stamp, "prompt_sha256": _sha(case["prompt"])}
        name = re.sub(r"[^A-Za-z0-9_.-]", "_", case["id"]) + ".json"
        (folder / name).write_text(json.dumps(case, indent=1), "utf-8")
        made.append(case["id"])

    for purpose in purposes:
        if purpose == "ask":
            for item in [i for i in ask_items if not i.get("expect", {}).get("refuse")][
                :per_purpose
            ]:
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


def load(folder: Path, purposes: Sequence[str] = ()) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for path in sorted(folder.glob("*.json")):
        loaded: object = json.loads(path.read_text("utf-8"))
        if isinstance(loaded, dict) and (not purposes or loaded.get("purpose") in purposes):
            cases.append(cast(dict[str, Any], loaded))
    return cases


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- run


def _settled(
    store: KernelStore, case: Mapping[str, Any], body: str, *, relabel: bool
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
        relabel=relabel,
    )
    return body, failures


def gate(store: KernelStore, case: Mapping[str, Any], body: str) -> list[artifacts.GateFailure]:
    """Why the production gate refuses a body for this case; empty when it does not."""
    return _settled(store, case, body, relabel=False)[1]


def _body(text: str) -> str:
    body = text.strip()
    if body.startswith("```"):
        body = body.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    return body


def write(store: KernelStore, case: Mapping[str, Any], model: str, complete: Complete) -> Written:
    """One contestant on one case: a draft and, while the gate refuses it, the revisions
    production gives: up to ``loop.REVISIONS`` for a readout, those of ``research.last_attempt``
    for a memo, one for any other purpose. The last attempt has a wrong currency label corrected,
    and is judged as it would be saved. A pause (``llm.deferrable``) is raised. A draft from the
    plan's fallback model is an error: it says nothing about the contestant."""
    purpose = str(case.get("purpose"))
    revisions = {"readout": loop.REVISIONS, "research": research.REVISIONS}.get(purpose, 1)
    out = Written()
    asked = str(case["prompt"])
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
        out.body, failures = _settled(store, case, _body(done.text), relabel=attempt == revisions)
        out.refused = bool(failures)
        if not failures or attempt == revisions:
            return out
        if purpose == "research" and research.last_attempt(attempt, failures):
            return out
        asked = loop.revision(out.body, failures, str(case["prompt"]), store=store)
    return out


def _judge(
    case: Mapping[str, Any], first: str, second: str, model: str, complete: Complete, tally: Tally
) -> str | None:
    """``A``, ``B`` or ``tie`` from one brand-blind judgment; ``None`` when the judge fails. A
    pause (``llm.deferrable``) is raised. A verdict has one judge, the model that answered first
    (the fallback, when the plan does not include ``model``): another one's answer is a failure."""
    asked = (
        f"<skill>\n{loop.skill('eval-judge')}\n</skill>\n\n<task>\n{str(case['prompt'])[:TASK_CHARS]}"
        f"\n</task>\n\n<response_a>\n{first}\n</response_a>\n\n<response_b>\n{second}\n"
        "</response_b>\n\nReturn only the JSON object."
    )
    try:
        done = complete(asked, model, str(case["ticker"]))
        tally.judged_by = tally.judged_by or done.model
        if done.model != tally.judged_by:
            return None
        text = _body(done.text)
        loaded: object = json.loads(text[text.find("{") : text.rfind("}") + 1])
    except llm.LLMError as error:
        if llm.deferrable(error):
            raise
        return None
    except ValueError:
        return None
    winner = cast(dict[str, Any], loaded).get("winner") if isinstance(loaded, dict) else None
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
) -> Tally:
    tally = Tally()
    for case in cases:
        tally.attempted += 1
        inc = write(store, case, incumbent, complete)
        cand = write(store, case, candidate, complete)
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
        ab = _judge(case, inc.body, cand.body, judge, complete, tally)  # A = incumbent
        ba = _judge(case, cand.body, inc.body, judge, complete, tally)  # A = candidate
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


def run(
    store: KernelStore,
    cases: Sequence[Mapping[str, Any]],
    *,
    candidate: str,
    complete: Complete,
    incumbent: str = llm.MODEL,
    judge: str | None = None,
    min_n: int = MIN_N,
    parity: float = PARITY,
    note: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate each purpose in the case set and record one verdict row per purpose. ``note``
    (the candidate's price and spend cap) is kept in each verdict's detail. ``judge`` pins the
    judge; ``judge_model_for`` picks it otherwise. A pause queues its purpose and every later
    one, which would meet the same limit."""
    chosen = judge_model_for([incumbent, candidate], pinned=judge)
    paused: llm.LLMError | None = None
    out: list[dict[str, Any]] = []
    for purpose in sorted({str(c["purpose"]) for c in cases}):
        group = [c for c in cases if c["purpose"] == purpose]
        started = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        tally = Tally()
        if paused is None:
            try:
                tally = contest(
                    store,
                    group,
                    incumbent=incumbent,
                    candidate=candidate,
                    judge=chosen.model,
                    complete=complete,
                )
            except llm.LLMError as error:  # only a pause is raised this far
                paused = error
        if paused is not None:
            sides = {"purpose": purpose, "incumbent": incumbent, "candidate": candidate}
            out.append(queue(store, JOB, paused, sides | chosen.detail() | {"policy": POLICY}))
            continue
        rec, label, reason = decide(tally, min_n=min_n, parity=parity)
        detail = (
            {
                "purpose": purpose,
                "incumbent": incumbent,
                "candidate": candidate,
                **chosen.detail(tally.judged_by),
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
                "parity_cases": min(o[0] + o[2] for o in tally.orders.values()),
            }
            | dict(note or {})
            | {k: v for k, v in vars(tally).items()}
        )
        own = not store.in_transaction
        if own:
            store.begin()
        run_id = store.insert_one(
            "runs",
            {
                "job": JOB,
                "started_at": started,
                "ended_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
                "status": "ok",
                "reason_code": rec,
                "detail_json": json.dumps(detail, default=str),
            },
        )
        if own:
            store.commit()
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
        if detail.get("incumbent") != llm.MODEL or detail.get("policy") != POLICY:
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
                "incumbent": llm.MODEL,
                "verdicts": [(r["run_id"], r["recommendation"], r["label"]) for r in rows[:6]],
                "switch_streak": len(streak),
                "pooled_parity_lower_bound": round(lower, 3),
                "ready": len(streak) >= STREAK and lower >= WILSON_LB,
            }
        )
    return out
