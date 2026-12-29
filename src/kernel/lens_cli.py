"""CLI for the lenses and governance records: ``lens``, ``respond``, ``tenets`` and ``eval``.
``__main__`` registers these commands and hands them here."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any, cast

from kernel import (
    cohesion,
    dcf,
    dcf_judge,
    decisions,
    lenses,
    llm,
    loop,
    modeleval,
    ownerbar,
    style,
    tenets,
)
from kernel.store import KernelStore

COMMANDS = ("lens", "respond", "tenets", "eval")
_LLM = {
    "lens": None,
    "tenets": {"distill"},
    "eval": {"run", "style", "grade", "decisions", "dcf", "cohesion"},
}


def register(commands: Any) -> None:
    """Add the subcommands to ``kernel``'s parser (``commands`` is its subparsers action)."""
    lens = commands.add_parser("lens", help="an on-request lens: bear case, red team, exec pay")
    lens.add_argument("kind", choices=sorted(lenses.KINDS))
    lens.add_argument("--db", type=Path, required=True)
    lens.add_argument("--ticker", action="append", help="issuer; red_team: the portfolio")
    lens.add_argument("--book", action="store_true", help="red_team: the cross-book attacks")
    lens.add_argument("--no-acquire", action="store_true", help="exec_pay: stored proxy only")
    lens.add_argument("--force", action="store_true", help="write again even when on file")
    answer = commands.add_parser("respond", help="answer a red-team item: refute, accept, defer")
    answer.add_argument("--db", type=Path, required=True)
    answer.add_argument("id", type=int)
    answer.add_argument("action", choices=lenses.RESPONSES)
    answer.add_argument("note", nargs="?", help="refute: your reason")
    held = commands.add_parser("tenets", help="the owner's investing tenets")
    held.add_argument("verb", choices=["list", "add", "approve", "reject", "revert", "distill"])
    held.add_argument("--db", type=Path, required=True)
    held.add_argument("--id", type=int)
    held.add_argument("--body", help="add: the tenet in your words")
    held.add_argument("--scope", help="add: tenet:<slug> or macro:<slug> to revise a belief")
    trial = commands.add_parser("eval", help="the model-eval procedure over frozen cases")
    trial.add_argument(
        "verb",
        choices=["capture", "run", "status", "style", "grade", "decisions", "dcf", "cohesion"],
    )
    trial.add_argument("--db", type=Path, required=True)
    trial.add_argument("--cases", type=Path, help="the case folder (outside the repository)")
    trial.add_argument("--purpose", action="append", choices=sorted(modeleval.KINDS))
    trial.add_argument("--per-purpose", type=int, default=3)
    trial.add_argument(
        "--ticker", help="grade, dcf, cohesion: the issuer whose newest artifacts are graded"
    )
    trial.add_argument(
        "--deterministic-only",
        action="store_true",
        help="cohesion: run Tier-1 deterministic checks only (zero LLM calls)",
    )
    trial.add_argument(
        "--allow-same-family",
        action="store_true",
        help="dcf: allow same-family review as an exploration review_note (never cleared)",
    )
    trial.add_argument(
        "--no-gate", action="store_true", help="dcf: run judge without deterministic gate findings"
    )
    trial.add_argument(
        "--accept-p1", type=int, metavar="N", help="dcf: accept finding N of the grade in force"
    )
    trial.add_argument("--reason", default="", help="dcf --accept-p1: the owner's reason")
    trial.add_argument(
        "--ask-set",
        type=Path,
        default=ASK_SET,
        help="capture: the Ask question set for ask cases (default: kernel/evals/ask_set.json)",
    )
    trial.add_argument(
        "--candidate",
        help="run: the model to test (gemini-* uses the Antigravity subscription, or the metered "
        "API with --spend-cap)",
    )
    trial.add_argument(
        "--spend-cap",
        type=float,
        help="run: permission to call a gemini-* candidate on the metered API, up to this many USD",
    )
    trial.add_argument("--incumbent", default=llm.MODEL)
    trial.add_argument(
        "--judge",
        help="the judge model (default: a model family that wrote none of what is judged)",
    )
    trial.add_argument("--min-n", type=int, default=modeleval.MIN_N)
    trial.add_argument("--parity", type=float, default=modeleval.PARITY)
    trial.add_argument(
        "--grade",
        action="store_true",
        help="style/decisions: also run live LLM judge against golden/rubric",
    )


ASK_SET = Path(__file__).with_name("evals") / "ask_set.json"


def _writer(store: KernelStore, purpose: str, model: str = llm.MODEL) -> Callable[[str, str], str]:
    """One membership call per prompt, each recorded as a ``runs`` row."""

    def write(prompt: str, ticker: str) -> str:
        done = recorded(store, purpose)(prompt, model, ticker)
        body = done.text.strip()
        if body.startswith("```"):
            body = body.split("\n", 1)[1].rsplit("```", 1)[0].strip()
        return body

    return write


def recorded(
    store: KernelStore, purpose: str, *, spend_cap_usd: float | None = None
) -> modeleval.Complete:
    """Subscription calls, recorded: Claude through ``claude -p``, Gemini through ``agy -p``. Only
    an eval run the owner gave a cap passes ``spend_cap_usd``: its ``gemini-*`` candidate then
    goes through ``llm.gemini`` (metered), and its calls stop once their cost in this run
    reaches the cap (``spend_cap``, counted as candidate errors). A model under Antigravity's
    own name, as the judge has, is never metered."""
    spent = [0.0]

    def metered(prompt: str, model: str, cap: float) -> llm.Completion:
        if spent[0] >= cap:
            raise llm.LLMError("spend_cap", model=model, transport=llm.GEMINI_TRANSPORT)
        key = llm.gemini_key()
        if key is None:
            raise llm.LLMError("no_gemini_key", model=model, transport=llm.GEMINI_TRANSPORT)
        try:
            done = llm.gemini(prompt, model=model, key=key)
        except llm.LLMError as error:
            spent[0] += error.cost_usd or 0.0
            raise
        spent[0] += done.cost_usd or 0.0
        return done

    def call(prompt: str, model: str) -> llm.Completion:
        if not llm.is_gemini(model):
            return llm.complete(prompt, model=model)
        if spend_cap_usd is None or model == llm.agy_model(model):
            return llm.agy_complete(prompt, model=llm.agy_model(model))
        return metered(prompt, model, spend_cap_usd)

    def complete(prompt: str, model: str, ticker: str) -> llm.Completion:
        try:
            done = call(prompt, model)
        except llm.LLMError as error:
            llm.record(store, error, ticker=ticker, purpose=purpose, prompt=prompt)
            raise
        llm.record(store, done, ticker=ticker, purpose=purpose, prompt=prompt)
        return done

    return complete


def _blocked(args: argparse.Namespace) -> bool:
    """LLM work stays out of the protected windows; the eval run owns the day-1 evening one."""
    verbs = _LLM.get(args.command, set())
    if verbs is not None and getattr(args, "verb", None) not in verbs:
        return False
    if args.command == "eval" and args.verb in {"style", "decisions"} and not args.grade:
        return False
    if args.command == "eval" and args.verb == "dcf" and args.accept_p1 is not None:
        return False
    if args.command == "eval" and args.verb == "cohesion" and args.deterministic_only:
        return False
    now = dt.datetime.now()
    morning = 3 * 60 + 55 <= now.hour * 60 + now.minute < 5 * 60 + 5
    return (
        morning
        if args.command == "eval" and args.verb not in {"dcf", "cohesion"}
        else loop.protected(now)
    )


def run(args: argparse.Namespace) -> int:
    if _blocked(args):
        print(f"kernel: refused: {loop.PROTECTED}", file=sys.stderr)
        return 4
    store = KernelStore.open(args.db)
    today = dt.date.today()
    try:
        out, ok = _dispatch(store, args, today)
    except (ValueError, KeyError) as error:
        print(f"kernel: {error}", file=sys.stderr)
        return 2
    except llm.LLMError as error:
        print(f"kernel: the AI call failed: {error}", file=sys.stderr)
        return 1
    finally:
        store.close()
    print(json.dumps(out, indent=2, default=str))
    return 0 if ok else 1


def _rows(rows: list[Any]) -> list[dict[str, Any]]:
    return [dict(r) | {"detail": json.loads(r["detail_json"] or "{}")} for r in rows]


def _dispatch(store: KernelStore, args: argparse.Namespace, today: dt.date) -> tuple[Any, bool]:
    if args.command == "lens":
        writer = _writer(store, args.kind)
        if args.book:
            done = lenses.write_book(store, writer, today=today, force=args.force)
            return asdict(done), done.status in {"saved", "skipped"}
        given: list[str] = args.ticker or []
        names = [t.upper() for t in given] or (
            store.portfolio_tickers() if args.kind == "red_team" else []
        )
        if not names:
            raise ValueError("pass --ticker")
        results: list[dict[str, Any]] = []
        for name in names:
            got: dict[str, Any] = {}
            if args.kind == "exec_pay" and not args.no_acquire:
                got["acquired"] = lenses.acquire_proxy(store, name, today)
                store.commit()
            done = lenses.write(
                store, args.kind, name, writer, today=today, model=llm.MODEL, force=args.force
            )
            results.append(asdict(done) | got)
        return results, all(r["status"] not in {"refused", "no_source"} for r in results)
    if args.command == "respond":
        return lenses.respond(store, args.id, args.action, args.note), True
    if args.command == "tenets":
        if args.verb == "add":
            return {"id": tenets.add(store, args.body, args.scope)}, True
        if args.verb == "distill":
            writer = _writer(store, "tenet_distill")
            return tenets.distill(store, lambda p: writer(p, "tenets"), on=today.isoformat()), True
        if args.verb in {"approve", "reject", "revert"}:
            act = {"approve": tenets.approve, "reject": tenets.reject, "revert": tenets.revert}
            return {"id": act[args.verb](store, args.id)}, True
        return {s: _rows(tenets.rows(store, s)) for s in ("current", "proposed")}, True
    if args.verb == "status":
        return modeleval.status(store), True
    if args.verb == "style":
        out: dict[str, Any] = {"cases": style.run_cases()}
        ok = out["cases"]["passed"] == out["cases"]["cases"]
        if args.grade:
            complete = recorded(store, "style_drift_grade")
            chosen = modeleval.judge_model_for([llm.MODEL], pinned=args.judge)
            about = chosen.detail()

            def judge(prompt: str) -> str:
                reply = complete(prompt, chosen.model, "BOOK")
                about.update(chosen.detail(reply.model))  # the plan's fallback may have answered
                return reply.text

            try:  # one call, or none with no attack on file
                out["grade"] = style.grade(store, judge, meta=about)
            except llm.LLMError as error:
                if not llm.deferrable(error):
                    raise
                out["grade"] = modeleval.queue(store, "style_drift_grade", error, chosen.detail())
            ok = ok and out["grade"]["status"] in {"graded", "no_attack", modeleval.QUEUED}
        return out, ok
    if args.verb == "decisions":
        if args.grade:
            complete = recorded(store, "decision_clarity_eval")
            grader = args.judge or llm.MODEL  # calibrates the grader that decisions use
            try:
                eval_out = decisions.run_eval_cases(lambda p, t: complete(p, grader, t).text)
            except llm.LLMError as error:
                if not llm.deferrable(error):
                    raise
                queued = modeleval.queue(store, "decision_clarity_eval", error, {"judge": grader})
                return {"cases": queued}, True
            stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
            store.insert_one(
                "runs",
                {
                    "job": "decision_clarity_eval",
                    "started_at": stamp,
                    "ended_at": stamp,
                    "status": "ok" if eval_out["passed"] == eval_out["cases"] else "failed",
                    "detail_json": json.dumps(eval_out, sort_keys=True),
                },
            )
            store.commit()
        else:
            eval_out = decisions.run_eval_cases()
        return {"cases": eval_out}, eval_out["passed"] == eval_out["cases"]
    if args.verb == "grade":
        if (
            not args.ticker
            or len(args.purpose or []) != 1
            or args.purpose[0] not in ownerbar.bar()["purposes"]
        ):
            raise ValueError("pass --ticker and one --purpose (readout, prebrief or research)")
        complete = recorded(store, ownerbar.JOB)
        ticker = str(args.ticker).upper()
        graded = ownerbar.grade(
            store,
            args.purpose[0],
            ticker,
            lambda p, model: complete(p, model, ticker),
            pinned=args.judge,
        )
        return graded, graded["status"] in {"graded", modeleval.QUEUED}
    if args.verb == "dcf":
        if not args.ticker:
            raise ValueError("pass --ticker")
        ticker, on = str(args.ticker).upper(), today.isoformat()
        if args.accept_p1 is not None:
            return dcf_judge.accept_p1(store, ticker, args.accept_p1, args.reason, on=on), True
        complete = recorded(store, dcf_judge.RUN_JOB)
        latest = dcf.latest(store, ticker)
        wrote = dcf_judge.authors(store, latest) if latest is not None else []
        grader = modeleval.judge_model_for(wrote or [llm.MODEL], pinned=args.judge).model
        graded = dcf_judge.grade_run(
            store,
            ticker,
            grader,
            lambda p: complete(p, grader, ticker).text,
            on=on,
            gate=not args.no_gate,
            allow_same_family=bool(args.allow_same_family),
        )
        return graded, graded["result"] == "cleared"
    if args.verb == "cohesion":
        if not args.ticker:
            raise ValueError("pass --ticker")
        ticker, on = str(args.ticker).upper(), today.isoformat()
        if args.deterministic_only:
            report = cohesion.check_cohesion(store, ticker, on=on)
            return report.as_dict(), report.ok
        complete = recorded(store, cohesion.JOB)
        wrote = cohesion.artifact_authors(store, ticker, on=on)
        grader = modeleval.judge_model_for(wrote or [llm.MODEL], pinned=args.judge).model
        graded = cohesion.grade_cohesion(
            store,
            ticker,
            grader,
            lambda p: complete(p, grader, ticker).text,
            on=on,
            gate=not args.no_gate,
        )
        return graded, graded["verdict"] == "coherent"
    if args.cases is None:
        raise ValueError("pass --cases")
    purposes = args.purpose or sorted(modeleval.KINDS)
    if args.verb == "capture":
        loaded: object = json.loads(args.ask_set.read_text()) if args.ask_set else {}
        held = cast(dict[str, Any], loaded) if isinstance(loaded, dict) else {}
        items = cast(list[dict[str, Any]], held.get("questions") or [])
        made = modeleval.capture(
            store, args.cases, purposes, per_purpose=args.per_purpose, ask_items=items
        )
        return {"cases": made}, bool(made)
    if not args.candidate:
        raise ValueError("pass --candidate")
    cases = modeleval.load(args.cases, args.purpose or ())
    candidate, note = str(args.candidate), dict[str, Any]()
    if llm.is_gemini(candidate) and args.spend_cap is None:
        candidate = llm.agy_model(candidate)
    elif llm.is_gemini(candidate) and candidate != llm.agy_model(candidate):
        note = {
            "candidate_spend_cap_usd": args.spend_cap,
            "candidate_usd_per_million": list(llm.GEMINI_USD_PER_MILLION),
        }
    verdicts = modeleval.run(
        store,
        cases,
        candidate=candidate,
        complete=recorded(store, "model_eval", spend_cap_usd=args.spend_cap),
        incumbent=args.incumbent,
        judge=args.judge,
        min_n=args.min_n,
        parity=args.parity,
        note=note,
    )
    return verdicts, bool(verdicts)
