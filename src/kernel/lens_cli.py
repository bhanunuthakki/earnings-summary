"""CLI for the lenses and the owner's judgement records: ``lens``, ``respond``, ``predictions``,
``tenets``, ``drafts`` and ``eval``. ``__main__`` registers these commands and hands them here."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any, cast

from kernel import drafts, lenses, llm, loop, modeleval, ownerbar, predictions, style, tenets
from kernel.store import KernelStore

COMMANDS = ("lens", "respond", "predictions", "tenets", "drafts", "eval")
_LLM = {
    "lens": None,
    "predictions": {"judge"},
    "tenets": {"distill"},
    "drafts": {"parse"},
    "eval": {"run", "style", "grade"},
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
    told = commands.add_parser("predictions", help="record predictions and judge due ones")
    told.add_argument("verb", choices=["list", "add", "judge"])
    told.add_argument("--db", type=Path, required=True)
    told.add_argument("--ticker")
    told.add_argument("--body", help="add: the prediction")
    told.add_argument("--due", help="add: first day it can be judged, YYYY-MM-DD")
    told.add_argument("--metric", help="add: a metric key, so code judges it")
    told.add_argument("--comparator", help="add: ge, gt, le, lt, eq or range")
    told.add_argument("--low", type=float)
    told.add_argument("--high", type=float)
    told.add_argument("--target", help="add: the quarter end the figure is for")
    told.add_argument("--no-llm", action="store_true", help="judge: figure predictions only")
    held = commands.add_parser("tenets", help="the owner's investing tenets")
    held.add_argument("verb", choices=["list", "add", "approve", "reject", "revert", "distill"])
    held.add_argument("--db", type=Path, required=True)
    held.add_argument("--id", type=int)
    held.add_argument("--body", help="add: the tenet in your words")
    held.add_argument("--scope", help="add: tenet:<slug> or macro:<slug> to revise a belief")
    draft = commands.add_parser(
        "drafts", help="decision drafts to confirm, correct, dismiss; set a falsifier"
    )
    draft.add_argument(
        "verb",
        choices=[
            "list",
            "sync",
            "parse",
            "confirm",
            "correct",
            "dismiss",
            "expire",
            "falsifier",
        ],
    )
    draft.add_argument("--db", type=Path, required=True)
    draft.add_argument("--id", type=int, help="the draft, or parse: the journal note")
    draft.add_argument("--set", dest="changes", action="append", default=[], help="KEY=VALUE")
    draft.add_argument("--tracker", help="sync: tracker API base (default $PORTFOLIO_TRACKER_URL)")
    draft.add_argument("--text", help="falsifier: what would prove the decision wrong")
    draft.add_argument("--drop", action="store_true", help="falsifier: remove it")
    trial = commands.add_parser("eval", help="the model-eval procedure over frozen cases")
    trial.add_argument("verb", choices=["capture", "run", "status", "style", "grade"])
    trial.add_argument("--db", type=Path, required=True)
    trial.add_argument("--cases", type=Path, help="the case folder (outside the repository)")
    trial.add_argument("--purpose", action="append", choices=sorted(modeleval.KINDS))
    trial.add_argument("--per-purpose", type=int, default=3)
    trial.add_argument("--ticker", help="grade: the issuer whose newest artifact is graded")
    trial.add_argument(
        "--ask-set",
        type=Path,
        default=ASK_SET,
        help="capture: the Ask question set for ask cases (default: kernel/evals/ask_set.json)",
    )
    trial.add_argument("--candidate", help="run: the model to test (gemini-* is metered)")
    trial.add_argument(
        "--spend-cap",
        type=float,
        default=SPEND_CAP_USD,
        help="run: stop a metered candidate's calls once they cost this many USD (default 15)",
    )
    trial.add_argument("--incumbent", default=llm.MODEL)
    trial.add_argument("--judge", default=modeleval.JUDGE_MODEL)
    trial.add_argument("--min-n", type=int, default=modeleval.MIN_N)
    trial.add_argument("--parity", type=float, default=modeleval.PARITY)
    trial.add_argument(
        "--grade", action="store_true", help="style: also grade the latest style-drift attack"
    )


ASK_SET = Path(__file__).with_name("evals") / "ask_set.json"
SPEND_CAP_USD = 15.0  # the owner's per-run cap on a metered eval candidate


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
    """Membership calls, recorded. Only the eval run passes ``spend_cap_usd``: a ``gemini-*``
    candidate then goes through ``llm.gemini`` (metered), and its calls stop once their cost
    in this run reaches the cap (``spend_cap``, counted as candidate errors)."""
    spent = [0.0]

    def metered(prompt: str, model: str) -> llm.Completion:
        if spend_cap_usd is None:
            raise llm.LLMError("gemini_not_enabled", model=model, transport=llm.GEMINI_TRANSPORT)
        if spent[0] >= spend_cap_usd:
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

    def complete(prompt: str, model: str, ticker: str) -> llm.Completion:
        try:
            done = (
                metered(prompt, model)
                if llm.is_gemini(model)
                else llm.complete(prompt, model=model)
            )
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
    if (args.command == "predictions" and args.no_llm) or (
        args.command == "eval" and args.verb == "style" and not args.grade
    ):
        return False
    now = dt.datetime.now()
    morning = 3 * 60 + 55 <= now.hour * 60 + now.minute < 5 * 60 + 5
    return morning if args.command == "eval" else loop.protected(now)


def run(args: argparse.Namespace) -> int:
    if _blocked(args):
        print("kernel: refused: protected LLM window", file=sys.stderr)
        return 4
    store = KernelStore.open(args.db)
    today = dt.date.today()
    try:
        out, ok = _dispatch(store, args, today)
    except (ValueError, KeyError) as error:
        print(f"kernel: {error}", file=sys.stderr)
        return 2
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
    if args.command == "predictions":
        if args.verb == "add":
            figure = (
                {k: getattr(args, k) for k in ("metric", "comparator", "low", "high", "target")}
                if args.metric
                else None
            )
            made = predictions.add(store, args.ticker, args.body, due=args.due, figure=figure)
            return {"id": made}, True
        if args.verb == "judge":
            label: str = args.ticker or "predictions"
            grade = _writer(store, "prediction_grade")

            def asked(prompt: str) -> str:
                return grade(prompt, label)

            return predictions.judge(
                store, today, None if args.no_llm else asked, args.ticker
            ), True
        issuer = store.issuer_id(args.ticker) if args.ticker else None
        rows = [r for r in store.journal(issuer_id=issuer) if r["kind"] == predictions.KIND]
        return _rows(rows), True
    if args.command == "tenets":
        if args.verb == "add":
            return {"id": tenets.add(store, args.body, args.scope)}, True
        if args.verb == "distill":
            writer = _writer(store, "tenet_distill")
            return tenets.distill(store, lambda p: writer(p, "tenets")), True
        if args.verb in {"approve", "reject", "revert"}:
            act = {"approve": tenets.approve, "reject": tenets.reject, "revert": tenets.revert}
            return {"id": act[args.verb](store, args.id)}, True
        return {s: _rows(tenets.rows(store, s)) for s in ("current", "proposed")}, True
    if args.command == "drafts":
        if args.verb == "sync":
            got = drafts.sync(store, args.tracker or os.environ.get("PORTFOLIO_TRACKER_URL"), today)
            return got, got["status"] == "ok"
        if args.verb == "parse":
            writer = _writer(store, "decision_draft_parse")
            return drafts.from_note(store, args.id, lambda p: writer(p, "drafts")), True
        if args.verb in {"confirm", "correct"}:
            changes = dict(c.split("=", 1) for c in args.changes) if args.verb == "correct" else {}
            return {"decision_id": drafts.confirm(store, args.id, changes)}, True
        if args.verb == "dismiss":
            return {"id": drafts.dismiss(store, args.id)}, True
        if args.verb == "expire":
            return {"expired": drafts.expire(store)}, True
        if args.verb == "falsifier":
            if args.id is None or bool(args.text) == args.drop:
                raise ValueError("falsifier needs --id and one of --text or --drop")
            return {
                "id": drafts.set_falsifier(store, args.id, None if args.drop else args.text)
            }, True
        return _rows(drafts.pending(store)), True
    if args.verb == "status":
        return modeleval.status(store), True
    if args.verb == "style":
        out: dict[str, Any] = {"cases": style.run_cases()}
        ok = out["cases"]["passed"] == out["cases"]["cases"]
        if args.grade:
            complete = recorded(store, "style_drift_grade")
            out["grade"] = style.grade(store, lambda p: complete(p, args.judge, "BOOK").text)
            ok = ok and out["grade"]["status"] in {"graded", "no_attack"}
        return out, ok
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
            store, args.purpose[0], ticker, lambda p: complete(p, args.judge, ticker).text
        )
        return graded, graded["status"] == "graded"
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
    verdicts = modeleval.run(
        store,
        cases,
        candidate=args.candidate,
        complete=recorded(store, "model_eval", spend_cap_usd=args.spend_cap),
        incumbent=args.incumbent,
        judge=args.judge,
        min_n=args.min_n,
        parity=args.parity,
        note={"candidate_spend_cap_usd": args.spend_cap}
        | (
            {"candidate_usd_per_million": list(llm.GEMINI_USD_PER_MILLION)}
            if llm.is_gemini(args.candidate)
            else {}
        ),
    )
    return verdicts, bool(verdicts)
