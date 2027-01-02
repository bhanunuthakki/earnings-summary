"""Kernel CLI: ``python -m kernel <command>``.

Commands: ``loop``, ``coverage``, ``acquire``, ``calc``, ``thesis``, ``decisions``, ``journal``, ``get``,
``passages``, ``save``, ``roster``, ``commitments``, ``prebrief``, ``ask``, ``ask-eval``, ``serve``,
``market``, ``value``, ``dcf``, ``portfolio``, ``research``, ``feeds``, ``backup``,
``restore``, ``drill``, ``offsite``, ``decrypt``, ``migrate``, ``doctor``; and from ``lens_cli``: ``lens``, ``respond``,
``tenets``, ``eval``; from ``chain``: ``chain``; from ``review``: ``review``; and from ``harness``: ``harness``.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, cast

from kernel import (
    acquire,
    artifacts,
    ask,
    audit,
    calc,
    call_kpis,
    chain,
    commitments,
    dcf,
    dcf_assume,
    dcf_check,
    dcf_tier,
    decisions,
    deck_notes,
    etf,
    extract,
    factors,
    facts,
    gdrive,
    guards,
    harness,
    insiders,
    ir_docs,
    journal,
    lens_cli,
    llm,
    loop,
    market,
    offsite,
    passages,
    portfolio,
    prebrief,
    protect,
    research,
    review,
    risk,
    roster,
    sweep,
    thesis,
    transcripts,
    valuation,
)
from kernel import store as kernel_store
from kernel.store import KernelStore


def main(argv: list[str] | None = None) -> int:
    """Run one command. A database at another schema version is refused with exit code 3."""
    try:
        return _command(argv)
    except kernel_store.SchemaVersionError as error:
        print(f"kernel: refused: {error}", file=sys.stderr)
        return 3
    except llm.LLMError as error:
        if error.reason == "protected_window":
            print(f"kernel: refused: {loop.PROTECTED}", file=sys.stderr)
            return 4
        raise


def _command(argv: list[str] | None) -> int:
    parser = argparse.ArgumentParser(prog="kernel")
    commands = parser.add_subparsers(dest="command", required=True)
    read = commands.add_parser("get", help="resolve admitted facts (facts.get) as JSON")
    read.add_argument("--db", type=Path, required=True)
    read.add_argument("--ticker", required=True)
    read.add_argument("--metric", action="append", required=True, help="metric key or label")
    read.add_argument("--period", action="append", help="period end, YYYY-MM-DD")
    read.add_argument("--period-type")
    read.add_argument("--as-of")
    decide = commands.add_parser("facts", help="owner decisions and preview-first fact repair")
    decide.add_argument("verb", choices=["override", "repair"])
    decide.add_argument("--db", type=Path, required=True)
    decide.add_argument("--fact", type=int, help="the fact id (f:<id>), for override")
    decide.add_argument("--action", choices=list(facts.ACTIONS), help="for override")
    decide.add_argument("--reason", help="the owner's reason, kept on record, for override")
    decide.add_argument("--ticker", help="ticker to preview/repair, for repair")
    decide.add_argument(
        "--apply", action="store_true", help="write superseding repair rows (default: preview)"
    )
    text = commands.add_parser("passages", help="search or list passages as JSON")
    text.add_argument("--db", type=Path, required=True)
    text.add_argument("--ticker")
    text.add_argument("--q", help="search words, ANDed")
    text.add_argument("--document", type=int, help="list one document's passages")
    text.add_argument("--limit", type=int, default=20)
    publish = commands.add_parser("save", help="gate and save an artifact (artifact.save)")
    publish.add_argument("--db", type=Path, required=True)
    publish.add_argument("--kind", required=True)
    publish.add_argument("--ticker", required=True)
    publish.add_argument("--period", required=True)
    publish.add_argument("--body", type=Path, required=True, help="Markdown body with cite tokens")
    publish.add_argument(
        "--input-file",
        type=Path,
        action="append",
        default=[],
        help="other evidence the writer used, hashed into the input key",
    )
    publish.add_argument("--model")
    publish.add_argument("--prompt-version")
    publish.add_argument("--dry-run", action="store_true", help="check only; write nothing")
    publish.add_argument(
        "--thesis-root",
        type=Path,
        default=thesis.DEFAULT_ROOT,
        help="folder of <TICKER>.json thesis files for [t:rule_id] cites",
    )
    fetch = commands.add_parser("acquire", help="fetch one source document and extract it")
    fetch.add_argument("--db", type=Path, required=True, help="kernel database; created if new")
    fetch.add_argument("--ticker", required=True)
    fetch.add_argument(
        "--period", "--period-end", required=True, help="period end the document is for"
    )
    source = fetch.add_mutually_exclusive_group(required=True)
    source.add_argument("--sec", action="store_true", help="the SEC companyfacts snapshot")
    source.add_argument("--url", help="an issuer document URL")
    source.add_argument("--file", type=Path, help="a local issuer document with no URL")
    fetch.add_argument("--kind", default="ir_transcript", help="document kind for --url/--file")
    fetch.add_argument("--cik", help="SEC CIK; looked up from the ticker when omitted")
    compute = commands.add_parser("calc", help="derive and store a registered formula")
    compute.add_argument("--db", type=Path, required=True)
    compute.add_argument("--ticker", required=True)
    compute.add_argument("--formula", action="append", required=True)
    compute.add_argument("--period", required=True)
    compute.add_argument("--period-type", required=True)
    judge = commands.add_parser("thesis", help="judge every break rule and store the verdicts")
    judge.add_argument(
        "action", nargs="?", choices=["audit"], help="audit: can each guard fire (no writes)"
    )
    judge.add_argument("--db", type=Path, required=True)
    judge.add_argument("--ticker", help="required to judge; audit: default every covered name")
    judge.add_argument("--period", help="quarter end to judge, YYYY-MM-DD")
    judge.add_argument("--quarters", type=int, default=8, help="audit: quarters to look at (>= 4)")
    judge.add_argument("--json", action="store_true", help="audit: JSON instead of a table")
    judge.add_argument("--root", type=Path, default=thesis.DEFAULT_ROOT, help="holdings folder")
    notes = commands.add_parser("journal", help="governance records: limits and red-team questions")
    notes.add_argument("--db", type=Path, required=True)
    verbs = notes.add_subparsers(dest="verb", required=True)
    entry = verbs.add_parser("add", help="add a governance entry (constraint, tenet, question)")
    entry.add_argument("body", nargs="?", default="")
    entry.add_argument("--kind", default="constraint", choices=journal.KINDS)
    entry.add_argument("--ticker")
    entry.add_argument("--author", default="owner", choices=("owner", "agent"))
    shown = verbs.add_parser("list", help="list governance entries as JSON")
    shown.add_argument("--ticker")
    shown.add_argument("--status", choices=journal.STATUSES)
    change = verbs.add_parser("act", help="archive, unarchive, resolve or supersede")
    change.add_argument("id", type=int)
    change.add_argument("action", choices=journal.ACTIONS)
    change.add_argument("value", nargs="?", help="resolution note or superseding body")
    lists = commands.add_parser("roster", help="portfolio (from the tracker) and owner lists")
    lists.add_argument("--db", type=Path, required=True)
    roster_verbs = lists.add_subparsers(dest="verb", required=True)
    pull = roster_verbs.add_parser("sync", help="set the portfolio from the Portfolio Tracker")
    pull.add_argument("--tracker", help="tracker API base (default $PORTFOLIO_TRACKER_URL)")
    roster_verbs.add_parser("list", help="the portfolio, evaluation list and watchlist")
    for verb in ("add", "remove"):
        edit = roster_verbs.add_parser(verb, help=f"{verb} a ticker on an owner list")
        edit.add_argument("ticker")
        edit.add_argument("--list", dest="name", default="evaluation", choices=roster.LISTS)
        edit.add_argument("--note")
    question = commands.add_parser("ask", help="answer one question from kernel evidence (gated)")
    question.add_argument("--db", type=Path, required=True)
    question.add_argument(
        "--ticker", help="issuer, or PORTFOLIO for the book; a follow-up keeps its scope"
    )
    question.add_argument("--period", help="quarter end; the latest readout quarter by default")
    question.add_argument("--conversation", type=int, help="follow-up turn in this conversation")
    question.add_argument("question")
    quotes = commands.add_parser("market", help="sync prices, consensus and FX (Yahoo Finance)")
    quotes.add_argument("--db", type=Path, required=True)
    quotes.add_argument("--ticker", action="append", help="issuer; the portfolio by default")
    quotes.add_argument("--no-peers", action="store_true", help="skip each name's peer set")
    quotes.add_argument("--book", action="store_true", help="also every name the book weights")
    worth = commands.add_parser("value", help="the dated, cited valuation line per issuer")
    worth.add_argument("--db", type=Path, required=True)
    worth.add_argument("--ticker", action="append", help="issuer; the portfolio by default")
    worth.add_argument("--as-of", default=None, help="YYYY-MM-DD (default today)")
    worth.add_argument(
        "--stamp",
        action="store_true",
        help="re-issue the latest readout and brief with the line (gated)",
    )
    model = commands.add_parser("dcf", help="dated DCF runs: show, new, edit, check, sheets")
    model.add_argument(
        "verb",
        choices=[
            "show",
            "new",
            "edit",
            "refresh",
            "rebuild",
            "check",
            "assume",
            "auth",
            "shared",
            "reprice-all",
            "signoff",
            "audit",
            "set-basis",
            "set-tier",
        ],
    )
    model.add_argument(
        "--reason",
        default="",
        help="signoff: why the value stands; set-basis: why it is right; set-tier: why this "
        "company differs; edit: why the owner changed the numbers",
    )
    model.add_argument(
        "--tier",
        choices=(*dcf_tier.TIERS, dcf_tier.DEFAULT),
        help="set-tier: the kind of DCF this company needs; default follows its list again",
    )
    model.add_argument(
        "--basis",
        choices=dcf.MARGIN_BASES,
        help="set-basis: gaap (the margin is after stock compensation) or ex_sbc (before it)",
    )
    model.add_argument("--note", help="shared: why the shared assumptions changed")
    model.add_argument("--db", type=Path, help="kernel database (all verbs but auth)")
    model.add_argument("--ticker", default="", help="the issuer (the per-issuer verbs)")
    model.add_argument(
        "--set", dest="changes", action="append", default=[], help="new/edit: KEY=VALUE"
    )
    model.add_argument(
        "--release",
        action="append",
        default=[],
        metavar="KEY",
        help="edit: give a number the owner set back to the evidence",
    )
    model.add_argument(
        "--preview", action="store_true", help="new/edit/rebuild: value it without saving"
    )
    model.add_argument(
        "--allow-jump",
        action="store_true",
        help="rebuild: save a value outside half to twice the old one, after the owner's yes",
    )
    model.add_argument(
        "--save",
        action="store_true",
        help="assume: save the proposal in --path; reprice-all: save the new runs; "
        "signoff/set-tier: record it; set-basis: save the new run",
    )
    model.add_argument(
        "--review",
        action="store_true",
        help="assume: run 2-pass preview diagnostics review and 1-shot text-only gate repair",
    )
    model.add_argument(
        "--path",
        type=Path,
        help="assume: the proposal file",
    )
    model.add_argument("--as-of", default=None, help="the run date, YYYY-MM-DD (default today)")
    book = commands.add_parser("portfolio", help="book weights and posture (never market values)")
    book.add_argument("verb", choices=["sync", "show", "cma-export"])
    book.add_argument("--db", type=Path, required=True)
    book.add_argument("--tracker", default=None, help="Portfolio Tracker API base")
    book.add_argument("--out", type=Path, help="cma-export: book_cma.json path")
    book.add_argument("--n-paths", type=int, default=50_000)
    book.add_argument("--seed", type=int, default=42)
    book.add_argument("--t-df", type=int, default=4)
    page = commands.add_parser(
        "risk", help="positioning and risk data, what-if, and ex-post audit (ratios only)"
    )
    page.add_argument("verb", choices=["sync", "show", "what-if", "audit"])
    page.add_argument("--db", type=Path, required=True)
    page.add_argument("--root", type=Path, default=thesis.DEFAULT_ROOT, help="holdings folder")
    page.add_argument("--as-of", default=None, help="as-of date YYYY-MM-DD (default today)")
    page.add_argument("--lookback", type=int, default=365, help="audit: lookback window in days")
    page.add_argument("--ticker", help="what-if: the candidate to add")
    page.add_argument("--weight", type=float, default=None, help="what-if: percent of the book")
    page.add_argument("--funding", choices=sorted(risk.ALL_FUNDING), default=None)
    page.add_argument(
        "--from",
        dest="from_sleeve",
        choices=["cash", "etf"],
        default=None,
        help="what-if: fund from cash or passive ETF sleeve",
    )
    page.add_argument(
        "--trim",
        action="append",
        default=[],
        help="what-if: TICKER:PCT to trim (repeatable, e.g. --trim VTI:5)",
    )
    page.add_argument(
        "--tracker", default=None, help="Portfolio Tracker API base for live tax lots"
    )
    page.add_argument("--tax-file", type=Path, default=None, help="tax profile JSON path")
    page.add_argument(
        "--with-tax", action="store_true", help="what-if: fetch live tax ladder from tracker"
    )
    heard = commands.add_parser("call-kpis", help="KPIs stated only on the call (membership LLM)")
    heard.add_argument("--db", type=Path, required=True)
    heard.add_argument("--ticker", required=True)
    heard.add_argument("--quarters", type=int, default=8)
    said = commands.add_parser("commitments", help="management claims: list or extract")
    said.add_argument("verb", choices=["list", "extract"])
    said.add_argument("--db", type=Path, required=True)
    said.add_argument("--ticker", help="list and extract: the issuer")
    said.add_argument("--period", help="extract: the quarter whose sources made the claims")
    brief = commands.add_parser("prebrief", help="write pre-earnings briefs that are due (gated)")
    brief.add_argument("--db", type=Path, required=True)
    brief.add_argument("--ticker", action="append", help="issuer; every portfolio name by default")
    brief.add_argument(
        "--as-of",
        default=None,
        help="the day to write as, YYYY-MM-DD, or 'due' for each name's due date (default today)",
    )
    study = commands.add_parser("research", help="a gated research memo from SEC reports")
    study.add_argument("--db", type=Path, required=True)
    study.add_argument("--ticker", required=True)
    study.add_argument("--no-acquire", action="store_true", help="use the stored sources only")
    trial = commands.add_parser("ask-eval", help="run an Ask question set and score it")
    trial.add_argument("--db", type=Path, required=True)
    trial.add_argument("--set", dest="items", type=Path, required=True, help="question set JSON")
    trial.add_argument("--only", action="append", help="question ids to run")
    read = commands.add_parser("serve", help="the owner's reader on 127.0.0.1 (loopback only)")
    read.add_argument("--db", type=Path, required=True)
    read.add_argument("--since", required=True, help="first period end for readouts due")
    read.add_argument("--root", type=Path, default=thesis.DEFAULT_ROOT, help="holdings folder")
    read.add_argument("--port", type=int, default=7431)
    cycle = commands.add_parser("loop", help="one earnings-loop pass (sync, readouts)")
    cycle.add_argument("--db", type=Path, required=True, help="kernel database; created if new")
    cycle.add_argument("--since", required=True, help="first period end to cover, YYYY-MM-DD")
    cycle.add_argument("--no-llm", action="store_true", help="sync only; write no readouts")
    cycle.add_argument("--no-sec", action="store_true", help="skip the SEC companyfacts sync")
    cycle.add_argument(
        "--tracker",
        default=None,
        help="Portfolio Tracker API base for the portfolio (default: $PORTFOLIO_TRACKER_URL "
        "or http://127.0.0.1:8000)",
    )
    cycle.add_argument("--no-tracker", action="store_true", help="keep the stored portfolio")
    cycle.add_argument("--root", type=Path, default=thesis.DEFAULT_ROOT, help="holdings folder")
    cycle.add_argument(
        "--cma-out", type=Path, help="daily book_cma.json (default: beside the database)"
    )
    cycle.add_argument(
        "--allow-api-key",
        action="store_true",
        help="owner permission for this run: on subscription quota, retry on CLAUDE_API_KEY (metered)",
    )
    cycle.add_argument(
        "--ticker",
        action="append",
        default=[],
        help="refresh only this name now (repeatable); daily duties wait for a full pass",
    )
    feed = commands.add_parser("feeds", help="one feed for some names: transcripts, insiders, ...")
    feed.add_argument(
        "feed",
        choices=[
            "transcripts",
            "insiders",
            "sweep",
            "tone",
            "factors",
            "factor",
            "etf",
            "ir-docs",
            "deck-links",
            "deck-notes",
            "releases",
            "sections",
            "bytes",
        ],
        help="bytes: fetch carried legacy documents again and keep a file only if it hashes to "
        "the stored sha256 (--ticker, --limit); deck-notes: read the slide decks on file from "
        "--since not read yet (LLM; --limit, default 3 decks); deck-links: the reported quarters "
        "without a deck and the Google Finance pages to open in the owner's Chrome, or with --links "
        "the links read there, to download; releases: read kept earnings releases from --since "
        "again for release lines added since (optional --metric filter); "
        "sections: split kept reports from --since again with the current section parser",
    )
    feed.add_argument("--db", type=Path, required=True)
    feed.add_argument("--ticker", action="append", help="default: the portfolio (etf: the fund)")
    feed.add_argument(
        "--covered",
        action="store_true",
        help="default to every covered name (portfolio and evaluation list) when --ticker is omitted",
    )
    feed.add_argument("--limit", type=int, help="bytes, deck-notes: at most this many documents")
    feed.add_argument("--since", default="2025-01-01", help="first period end or filing date")
    feed.add_argument(
        "--metric",
        action="append",
        help="releases: only add these metric keys (repeatable)",
    )
    feed.add_argument("--links", type=Path, help="deck-links: a JSON list (- for stdin), each "
                      '{"ticker", "quarter": "Q3 2026", "label", "url" or null}')  # fmt: skip
    feed.add_argument("--root", type=Path, default=thesis.DEFAULT_ROOT, help="holdings folder")
    feed.add_argument("--factor", help="factor: the taxonomy label the owner sets")
    feed.add_argument("--loading", type=float, help="factor: the owner's loading, 0 to 1")
    feed.add_argument("--note", help="factor: the owner's reason")
    report = commands.add_parser("coverage", help="sources and readouts per portfolio issuer")
    report.add_argument("--db", type=Path, required=True)
    report.add_argument("--since", required=True)
    keep = commands.add_parser("backup", help="consistent copy of the database and its blobs")
    keep.add_argument("--db", type=Path, required=True)
    keep.add_argument("--to", type=Path, required=True, help="backup folder")
    keep.add_argument("--keep", type=int, help="then delete all but the newest N backups")
    keep.add_argument("--root", type=Path, default=thesis.DEFAULT_ROOT, help="holdings folder")
    drill = commands.add_parser("drill", help="restore the newest backup to scratch and check it")
    drill.add_argument("--from", dest="source", type=Path, required=True, help="backup folder")
    drill.add_argument("--scratch", type=Path, required=True, help="folder for the throwaway copy")
    drill.add_argument("--force", action="store_true", help="run even if a drill is not due")
    away = commands.add_parser("offsite", help="seal the newest backup and upload it to Drive")
    away.add_argument("--from", dest="source", type=Path, required=True, help="backup folder")
    away.add_argument("--keep", type=int, default=30, help="databases kept on Drive")
    unseal = commands.add_parser("decrypt", help="open a downloaded .gz.enc file or blob folder")
    unseal.add_argument("--from", dest="source", type=Path, required=True)
    unseal.add_argument("--to", type=Path, required=True)
    back = commands.add_parser("restore", help="restore a backup to a new database path")
    back.add_argument("--from", dest="source", type=Path, required=True, help="backup .db file")
    back.add_argument("--db", type=Path, required=True, help="new database path")
    back.add_argument("--owner-to", type=Path, help="also write the thesis and owner files here")
    move = commands.add_parser("migrate", help="back up, then apply schema migrations in order")
    move.add_argument("--db", type=Path, required=True)
    move.add_argument("--backup-to", type=Path, required=True, help="backup folder")
    check = commands.add_parser("doctor", help="integrity, blobs, CLI sign-in, overdue readouts")
    check.add_argument("--db", type=Path, required=True)
    check.add_argument("--since", required=True, help="first period end to check, YYYY-MM-DD")
    check.add_argument("--no-cli", action="store_true", help="skip the claude sign-in check")
    check.add_argument("--backups", type=Path, help="also fail on a stale backup or drill here")
    check.add_argument("--root", type=Path, default=thesis.DEFAULT_ROOT, help="holdings folder")
    decisions.register(commands)
    lens_cli.register(commands)
    chain.register(commands)
    review.register(commands)
    harness.register(commands)
    args = parser.parse_args(argv)
    if args.command == "decisions":
        return decisions.run(args)
    if args.command in lens_cli.COMMANDS:
        return lens_cli.run(args)
    if args.command == "chain":
        return chain.run(args)
    if args.command == "review":
        return review.run(args)
    if args.command == "harness":
        return harness.run(args)

    if args.command in {"backup", "migrate"}:
        store = KernelStore.open(args.db, any_version=True)
        made = protect.backup(
            store,
            args.to if args.command == "backup" else args.backup_to,
            owner_root=args.root if args.command == "backup" else None,
        )
        store.close()
        if made["integrity"]:
            print(json.dumps(made, indent=2))
            return 1
        if args.command == "migrate":
            made = {"backup": made["backup"], "applied": kernel_store.migrate(args.db)}
        elif args.keep is not None:
            made["pruned"] = protect.prune(args.to, args.keep)
        print(json.dumps(made, indent=2))
        return 0

    if args.command == "offsite":
        sent = offsite.run(args.source, keep=args.keep)
        print(json.dumps(sent, indent=2))
        return 0 if sent["ok"] else 1

    if args.command == "decrypt":
        print(json.dumps(offsite.decrypt_all(args.source, args.to, offsite.key()), indent=2))
        return 0

    if args.command == "drill":
        verdict = protect.drill(args.source, args.scratch, force=args.force)
        print(json.dumps(verdict, indent=2))
        return 0 if verdict["ok"] else 2 if verdict["status"] == "no_backup" else 1

    if args.command == "restore":
        done = protect.restore(args.source, args.db, owner_to=args.owner_to)
        print(json.dumps(done, indent=2))
        return 0 if done["ok"] else 1

    if args.command == "doctor":
        store = KernelStore.open(args.db)
        report = protect.doctor(
            store,
            since=args.since,
            cli=not args.no_cli,
            backup_folder=args.backups,
            root=args.root,
        )
        store.close()
        print(json.dumps(report, indent=2, default=str))
        return 0 if report["ok"] else 1

    if args.command == "loop":
        store = KernelStore.open(args.db) if args.db.exists() else KernelStore.create(args.db)
        writer = (
            None
            if args.no_llm
            else llm.writer(store, "post_earnings_readout", allow_api_key=args.allow_api_key)
        )
        result = loop.run_once(
            store,
            args.db,
            since=args.since,
            writer=writer,
            model=harness.route(store, loop.KIND).model,
            sec=not args.no_sec,
            tracker=None
            if args.no_tracker
            else args.tracker or os.environ.get("PORTFOLIO_TRACKER_URL") or roster.TRACKER_URL,
            brief_writer=None
            if args.no_llm
            else llm.writer(store, prebrief.KIND, allow_api_key=args.allow_api_key),
            claims_writer=None
            if args.no_llm
            else llm.writer(store, "commitments", allow_api_key=args.allow_api_key),
            tone_writer=None
            if args.no_llm
            else llm.writer(store, "transcript_qa_judgment", allow_api_key=args.allow_api_key),
            kpi_writer=None  # membership only: metered spend is not approved for it
            if args.no_llm
            else llm.writer(store, "call_kpis"),
            deck_writer=None  # membership only, as call_kpis
            if args.no_llm
            else llm.writer(store, "deck_notes"),
            decision_grader=None if args.no_llm else decisions.live_grader(store),
            risk_source=None if args.no_sec else market.Yahoo(),
            root=args.root,
            cma_out=args.cma_out or args.db.with_name("book_cma.json"),
            only=args.ticker,
        )
        store.close()
        print(json.dumps(result, indent=2, default=str))
        return 0 if result["status"] in {"ok", "skipped"} else 1

    if args.command == "feeds":
        store = KernelStore.open(args.db)
        try:
            done = _feeds(store, args)
        except ValueError as error:
            print(f"kernel: refused: {error}", file=sys.stderr)
            return 4
        finally:
            store.close()
        print(json.dumps(done, indent=2, default=str))
        return 0

    if args.command == "coverage":
        store = KernelStore.open(args.db)
        rows = loop.coverage(store, since=args.since)
        store.close()
        print(json.dumps(rows, indent=2))
        return 0

    if args.command == "calc":
        store = KernelStore.open(args.db)
        out: list[dict[str, object]] = []
        for formula_id in args.formula:
            got = calc.derive(store, args.ticker, formula_id, args.period, args.period_type)
            if isinstance(got, calc.Failure):
                out.append({"formula": formula_id, "failed": got.reason})
            else:
                fact_id, derivation = got
                out.append(
                    {
                        "formula": formula_id,
                        "cite": f"[f:{fact_id}]",
                        "value": derivation.value,
                        "unit": derivation.unit,
                    }
                )
        store.close()
        print(json.dumps(out, indent=2))
        return 0 if all("cite" in item for item in out) else 1

    if args.command == "journal":
        store = KernelStore.open(args.db)
        try:
            if args.verb == "add":
                made = journal.add(
                    store, body=args.body, kind=args.kind, ticker=args.ticker, author=args.author
                )
                print(json.dumps({"id": made}))
            elif args.verb == "act":
                print(json.dumps({"id": journal.act(store, args.id, args.action, args.value)}))
            else:
                issuer = store.issuer_id(args.ticker) if args.ticker else None
                rows = store.journal(issuer_id=issuer, status=args.status)
                print(json.dumps([dict(row) for row in rows], indent=2, default=str))
        except ValueError as error:
            print(f"kernel: {error}", file=sys.stderr)
            return 2
        finally:
            store.close()
        return 0

    if args.command == "roster":
        store = KernelStore.open(args.db)
        try:
            if args.verb == "sync":
                listed: object = roster.sync_portfolio(store, args.tracker)
            elif args.verb == "list":
                listed = {
                    "portfolio": store.portfolio_tickers(),
                    **{name: roster.owner_list(store, name) for name in roster.LISTS},
                }
            else:
                listed = {
                    "changed": roster.change(
                        store, args.name, args.ticker, add=args.verb == "add", note=args.note
                    )
                }
        finally:
            store.close()
        print(json.dumps(listed, indent=2, default=str))
        return 0

    if args.command == "call-kpis":
        if loop.in_protected_window():
            print(f"kernel: refused: {loop.PROTECTED}", file=sys.stderr)
            return 4
        store = KernelStore.open(args.db)
        try:
            ticker = args.ticker.upper()
            written = llm.writer(store, "call_kpis")
            done = call_kpis.run(
                store, ticker, lambda asked: written(asked, ticker), quarters=args.quarters,
                model=harness.route(store, "call_kpis").model,
            )  # fmt: skip
        finally:
            store.close()
        print(json.dumps(done, indent=2))
        return 0 if all(d["status"] != "failed" for d in done) else 1

    if args.command == "commitments":
        store = KernelStore.open(args.db)
        try:
            if not args.ticker:
                print("kernel: refused: --ticker is required", file=sys.stderr)
                return 4
            if args.verb == "list":
                ticker = args.ticker.upper()
                rows = [
                    asdict(o)
                    for target in sorted({c.target for c in commitments.claims(store, ticker)})
                    for o in commitments.judge(store, ticker, target)
                ]
                print(json.dumps(rows, indent=2))
                return 0
            if not args.period:
                print("kernel: refused: --period is required", file=sys.stderr)
                return 4
            if loop.in_protected_window():
                print(f"kernel: refused: {loop.PROTECTED}", file=sys.stderr)
                return 4
            written = llm.writer(store, "commitments")
            done = commitments.extract(
                store,
                args.ticker.upper(),
                args.period,
                lambda asked: written(asked, args.ticker.upper()),
                model=harness.route(store, "commitments").model,
            )
            print(json.dumps(done, indent=2))
            return 1 if done["status"].startswith("parse_failed") else 0
        finally:
            store.close()

    if args.command == "research":
        if loop.in_protected_window():
            print(f"kernel: refused: {loop.PROTECTED}", file=sys.stderr)
            return 4
        store = KernelStore.open(args.db)
        today, ticker = dt.date.today(), args.ticker.upper()
        try:
            with store.autocommit():  # no fetch holds the write lock
                got = [] if args.no_acquire else research.acquire_sources(store, ticker, today)
            memo = research.write(
                store,
                ticker,
                llm.writer(store, research.KIND),
                today=today,
                model=harness.route(store, research.KIND).model,
                plan_first=True,
            )
        finally:
            store.close()
        memo.acquired = got
        print(json.dumps(asdict(memo), indent=2))
        return 0 if memo.status in {"saved", "reused"} else 1

    if args.command == "prebrief":
        if loop.in_protected_window():
            print(f"kernel: refused: {loop.PROTECTED}", file=sys.stderr)
            return 4
        store = KernelStore.open(args.db)
        writer = llm.writer(store, prebrief.KIND)
        results: list[dict[str, Any]] = []
        try:
            for ticker in args.ticker or store.portfolio_tickers():
                plan = prebrief.schedule(store, ticker.upper())
                if args.as_of == "due":
                    as_of = dt.date.fromisoformat(plan.due) if plan else dt.date.today()
                else:
                    as_of = dt.date.fromisoformat(args.as_of) if args.as_of else dt.date.today()
                got = prebrief.write(
                    store,
                    ticker,
                    writer,
                    as_of=as_of,
                    model=harness.route(store, prebrief.KIND).model,
                )
                results.append(asdict(got) | {"as_of": as_of.isoformat()})
        finally:
            store.close()
        print(json.dumps(results, indent=2))
        return 0 if all(r["status"] not in {"refused", "failed"} for r in results) else 1

    if args.command in {"ask", "ask-eval"}:
        if loop.in_protected_window():
            print(f"kernel: refused: {loop.PROTECTED}", file=sys.stderr)
            return 4
        store = KernelStore.open(args.db)
        asked_in = args.conversation if args.command == "ask" else None
        about = (args.ticker or "") if args.command == "ask" else ""
        asked_as = ask.purpose(store, about, asked_in)
        written = llm.writer(store, asked_as)

        def answer_writer(prompt: str) -> str:
            return written(prompt, (args.ticker or "ask") if args.command == "ask" else "ask-eval")

        try:
            if args.command == "ask":
                if args.ticker is None and args.conversation is None:
                    print("pass --ticker or --conversation", file=sys.stderr)
                    return 2
                got = ask.ask(
                    store,
                    args.ticker or "",
                    args.question,
                    answer_writer,
                    period_end=args.period,
                    model=harness.route(store, asked_as).model,
                    conversation_id=args.conversation,
                )
                print(json.dumps(asdict(got), indent=2))
                return 0 if got.status in {"answered", "no_evidence"} else 1
            items = json.loads(args.items.read_text())["questions"]
            if args.only:
                items = [item for item in items if item["id"] in set(args.only)]
            report = ask.evaluate(
                store, items, answer_writer, model=harness.route(store, asked_as).model
            )
            print(json.dumps(report, indent=2))
            return 0
        finally:
            store.close()

    if args.command == "serve":
        from kernel import reader  # the page code loads only when serving

        def asker(
            store: KernelStore, ticker: str, question: str, conversation: int | None
        ) -> int | None:
            if loop.in_protected_window():
                raise ValueError(loop.PROTECTED)
            asked_as = ask.purpose(store, ticker, conversation)
            written = llm.writer(store, asked_as)
            try:
                got = ask.ask(
                    store,
                    ticker,
                    question,
                    lambda p: written(p, ticker or "ask"),
                    model=harness.route(store, asked_as).model,
                    conversation_id=conversation,
                )
            except llm.LLMError as error:  # recorded in runs; the page gets the reason only
                raise ValueError(f"the LLM call failed ({error.reason})") from None
            if got.conversation_id is None:
                raise ValueError(got.body)
            return got.conversation_id

        def assume(store: KernelStore, ticker: str) -> dict[str, Any]:
            if loop.in_protected_window():
                raise ValueError(loop.PROTECTED)
            return dcf_assume.propose(store, ticker, on=dt.date.today().isoformat(), review=True)

        tools = reader.Tools(ask=asker, assume=assume)
        reader.serve(args.db, root=args.root, since=args.since, port=args.port, tools=tools)
        return 0

    if args.command == "thesis" and args.action == "audit":
        store = KernelStore.open(args.db)
        names = [args.ticker.upper()] if args.ticker else loop.covered(store, args.root)
        found = guards.audit_all(store, names, args.root, max(args.quarters, guards.MIN_QUARTERS))
        bare = guards.naked(store, names, args.root, found)
        store.close()
        print(
            json.dumps({"audits": [asdict(a) for a in found], "naked": bare}, indent=2)
            if args.json
            else guards.table(found, bare)
        )
        return 0

    if args.command == "thesis":
        if not (args.ticker and args.period):
            print("kernel: thesis needs --ticker and --period", file=sys.stderr)
            return 2
        store = KernelStore.open(args.db)
        owner = thesis.get(args.ticker, args.root)
        verdicts = thesis.check(store, args.ticker, args.period, owner)
        store.close()
        if verdicts and not any(v.rule_id.startswith(thesis.CASE) for v in verdicts):
            print(
                f"kernel: no rule could be judged for {args.ticker} at {args.period}; "
                "no case verdict",
                file=sys.stderr,
            )
        print(json.dumps([{"cite": f"[t:{v.rule_id}]", **asdict(v)} for v in verdicts], indent=2))
        return 0 if owner is not None else 1

    if args.command == "acquire":
        store = KernelStore.open(args.db) if args.db.exists() else KernelStore.create(args.db)
        with store.autocommit():  # no fetch holds the write lock
            got = (
                acquire.sec_sync(store, ticker=args.ticker, period_end=args.period, cik=args.cik)
                if args.sec
                else acquire.local_file(
                    store,
                    ticker=args.ticker,
                    name=args.file.name,
                    content=args.file.read_bytes(),
                    kind=args.kind,
                    period_end=args.period,
                )
                if args.file
                else acquire.fetch(
                    store,
                    ticker=args.ticker,
                    url=args.url,
                    kind=args.kind,
                    period_end=args.period,
                )
            )
            done = extract.document(store, got.document_id) if got.document_id is not None else None
        store.close()
        print(json.dumps({"acquire": asdict(got), "extract": done and asdict(done)}, indent=2))
        return 0 if done is not None and done.status in {"extracted", "reused"} else 1

    if args.command == "save":
        body = args.body.read_text(encoding="utf-8")
        store = KernelStore.open(args.db)
        owner_thesis = thesis.get(args.ticker, args.thesis_root)
        failures, citations = artifacts.check(
            store, body, owner_thesis, issuer_id=store.issuer_id(args.ticker)
        )
        if failures or args.dry_run:
            store.close()
            print(json.dumps({"saved": False, "failures": [asdict(f) for f in failures]}, indent=2))
            return 1 if failures else 0
        key = artifacts.input_hash(  # the body too: an edited text is a new version
            [body, json.dumps(citations, sort_keys=True)]
            + [path.read_text(encoding="utf-8") for path in args.input_file]
        )
        result = artifacts.save(
            store,
            kind=args.kind,
            ticker=args.ticker,
            period_end=args.period,
            body_md=body,
            input_sha256=key,
            model=args.model,
            prompt_version=args.prompt_version,
            thesis=owner_thesis,
        )
        store.close()
        print(json.dumps(asdict(result), indent=2, default=str))
        return 0 if result.saved else 1

    if args.command == "get":
        store = KernelStore.open(args.db)
        result = facts.get(
            store,
            args.ticker,
            args.metric,
            periods=args.period,
            period_type=args.period_type,
            as_of=args.as_of,
        )
        store.close()
        print(json.dumps(asdict(result), indent=2, default=str))
        return 0
    if args.command == "facts":
        store = KernelStore.open(args.db)
        try:
            if args.verb == "repair":
                if not args.ticker:
                    raise ValueError("--ticker is required for facts repair")
                print(
                    json.dumps(
                        extract.repair_facts(store, args.ticker, apply=bool(args.apply)),
                        indent=2,
                        default=str,
                    )
                )
            else:
                if args.fact is None or not args.action or not args.reason:
                    raise ValueError("--fact, --action, and --reason are required for override")
                print(json.dumps(facts.override(store, args.fact, args.action, args.reason)))
        except ValueError as error:
            print(f"kernel: refused: {error}", file=sys.stderr)
            return 4
        finally:
            store.close()
        return 0
    if args.command == "risk":
        store = KernelStore.open(args.db)
        try:
            day = dt.date.fromisoformat(args.as_of) if args.as_of else dt.date.today()
            if args.verb == "sync":
                with store.autocommit():  # it fetches between writes
                    got: object = risk.sync(store, market.Yahoo(), today=day)
            elif args.verb == "audit":
                got = audit.audit(
                    store, day.isoformat(), root=args.root, lookback_days=args.lookback
                )
            elif args.verb == "what-if":
                trims: dict[str, float] = {}
                for spec in args.trim:
                    if ":" not in spec:
                        print(f"kernel: --trim must be TICKER:PCT, got {spec!r}", file=sys.stderr)
                        return 2
                    t_part, w_part = spec.split(":", 1)
                    trims[t_part.strip().upper()] = float(w_part) / 100
                weight_pct = (
                    args.weight
                    if args.weight is not None
                    else (sum(trims.values()) * 100 if trims else 5.0)
                )
                funding = args.from_sleeve or args.funding or ("swap" if trims else "new_cash")
                tax = (
                    risk.live_tax_ladder(
                        args.tracker, today=day, root=args.root, tax_file=args.tax_file
                    )
                    if funding != "new_cash" and (args.with_tax or args.tracker)
                    else None
                )
                got = risk.what_if(
                    store,
                    str(args.ticker),
                    weight_pct / 100,
                    day.isoformat(),
                    funding,
                    trim=trims or None,
                    root=args.root,
                    tax=tax,
                )
            else:
                got = risk.report(
                    store, day.isoformat(), args.root, tracker=args.tracker, tax_file=args.tax_file
                )
        except ValueError as error:
            print(f"kernel: {error}", file=sys.stderr)
            return 2
        finally:
            store.close()
        print(json.dumps(got, indent=2, default=str))
        return 0
    if args.command == "dcf" and args.verb == "auth":
        try:  # prints the token's path only, never its contents
            print(json.dumps({"status": "ok", "token_path": str(gdrive.authorize())}))
        except (dcf.DcfError, gdrive.DriveError) as error:
            print(f"kernel: {error}", file=sys.stderr)
            return 1
        return 0
    if args.command in {"market", "value", "dcf", "portfolio"}:
        if args.db is None:
            print(f"kernel: {args.command} needs --db", file=sys.stderr)
            return 2
        return _valuation_command(args)
    if args.command == "passages":
        if (args.q is None) == (args.document is None):
            print("pass exactly one of --q and --document", file=sys.stderr)
            return 2
        store = KernelStore.open(args.db)
        found = (
            passages.document(store, args.document)
            if args.document is not None
            else passages.search(store, args.q, ticker=args.ticker, limit=args.limit)
        )
        store.close()
        print(json.dumps([asdict(passage) for passage in found], indent=2))
        return 0
    return 2  # argparse already refused any other command


def _feeds(store: KernelStore, args: argparse.Namespace) -> dict[str, Any]:
    """Run one feed for each named ticker (default: the portfolio; ``--covered``: plus evaluation)."""
    if args.feed == "bytes":  # default: every carried document, not only the portfolio
        tickers = args.ticker or (loop.covered(store, args.root) if args.covered else None)
        return acquire.restore_bytes(store, tickers=tickers, limit=args.limit)
    default_names = loop.covered(store, args.root) if args.covered else store.portfolio_tickers()
    names = [t.upper() for t in args.ticker or default_names]
    today = dt.date.today()
    if args.feed == "etf":
        return {t: etf.overlap(store, t) for t in names}
    if args.feed == "deck-links":
        if args.links is None:
            return {"missing": ir_docs.missing(store, names, since=args.since)}
        said = sys.stdin.read() if str(args.links) == "-" else args.links.read_text("utf-8")
        links: object = json.loads(said)
        if not isinstance(links, list):
            raise ValueError("--links must hold a JSON list of objects")
        entries = cast("list[object]", links)
        named = [cast("dict[str, Any]", e) for e in entries if isinstance(e, dict)]
        if len(named) != len(entries):
            raise ValueError("--links must hold a JSON list of objects")
        got = ir_docs.add(store, named, since=args.since)
        return {"links": [asdict(item) for item in got]}
    if args.feed == "factor":
        if len(names) != 1 or args.factor is None or args.loading is None:
            raise ValueError("factor needs one --ticker, --factor and --loading")
        return {"id": factors.edit(store, names[0], args.factor, args.loading, args.note)}
    if args.feed in {"factors", "tone", "deck-notes"} and loop.in_protected_window():
        raise ValueError(loop.PROTECTED)
    if args.feed == "deck-notes":
        decks = deck_notes.Reader(
            store, llm.writer(store, "deck_notes"), model="purpose:deck_notes",
            left=args.limit or deck_notes.PER_PASS,
        )  # fmt: skip
        for ticker in names:
            for period_end in loop.due_periods(store, ticker, args.since):
                decks.read(ticker, period_end)
        return {"decks": decks.said}
    out: dict[str, Any] = {}
    written = llm.writer(
        store,
        "business_factor_taxonomy" if args.feed == "factors" else "transcript_qa_judgment",
    )
    for ticker in names:
        if args.feed == "tone":
            out[ticker] = sweep.score_tone(store, ticker, lambda p, t=ticker: written(p, t))
            continue
        if args.feed == "factors":
            out[ticker] = factors.refresh(
                store,
                ticker,
                lambda p, t=ticker: written(p, t),
                root=args.root,
                model=harness.route(store, "business_factor_taxonomy").model,
            )
            continue
        if args.feed == "ir-docs":
            out[ticker] = [asdict(item) for item in ir_docs.sync(store, ticker, since=args.since)]
            continue
        if args.feed in {"transcripts", "insiders", "sweep"}:
            with store.autocommit():  # they fetch between writes: no fetch holds the write lock
                if args.feed == "transcripts":
                    found = transcripts.sync(store, ticker, since=args.since, today=today)
                    out[ticker] = [asdict(f) for f in found]
                elif args.feed == "insiders":
                    out[ticker] = insiders.sync(store, ticker, since=args.since)
                else:
                    out[ticker] = sweep.run(store, ticker)
            continue
        store.begin()
        if args.feed == "releases":
            issuer_id = store.issuer_id(ticker)
            kept = (
                store.documents(issuer_id=issuer_id, kinds=sorted(extract.RELEASE_KINDS))
                if issuer_id is not None
                else []
            )
            if args.since:
                kept = [
                    doc
                    for doc in kept
                    if max(str(doc["period_end"] or "")[:10], str(doc["filed_at"] or "")[:10])
                    >= args.since
                ]
            metrics = args.metric or None
            out[ticker] = sum(
                extract.reread_release(store, int(doc["id"]), metrics=metrics) for doc in kept
            )
        else:
            issuer_id = store.issuer_id(ticker)
            out[ticker] = (
                extract.resection_issuer(store, issuer_id, since=args.since) if issuer_id else 0
            )
        store.commit()
    if args.feed == "factors":
        out["book"] = factors.book_vector(store)
    if args.feed == "sweep":
        store.begin()
        out["book_similarity"] = sweep.similarity(store)
        store.commit()
    return out


def _day(text: str | None) -> dt.date:
    return dt.date.fromisoformat(text) if text else dt.date.today()


def _dcf_check(store: KernelStore, row: sqlite3.Row) -> int:
    """Run deterministic DCF checks on the stored run; return 1 on any block."""
    ticker = str(row["ticker"])
    report = dcf_check.check_run(store, row)
    for finding in report.findings:
        print(finding)
    print(
        f"{ticker}: {len(report.blocks)} blocks, {len(report.escalations)} escalations, "
        f"{len(report.flags)} flags"
    )
    return 0 if report.ok else 1


def _valuation_command(args: argparse.Namespace) -> int:
    """``market``, ``value``, ``dcf`` and ``portfolio``. Prints weights and ratios only."""
    store = KernelStore.open(args.db)
    try:
        given: object = getattr(args, "ticker", None)
        raw = [given] if isinstance(given, str) else cast(list[str], given or [])
        tickers: list[str] = [str(t).upper() for t in raw]
        if args.command == "market":
            names: list[str] = tickers or store.portfolio_tickers()
            if args.book:
                names += [
                    t
                    for t in portfolio.book(store)["weights"]
                    if t not in names and t not in portfolio.CASH_LIKE
                ]
            done = valuation.sync_market(
                store, names, dt.date.today(), with_peers=not args.no_peers
            )
            print(json.dumps([asdict(d) for d in done], indent=2))
            return 0 if all(d.status == "ok" for d in done) else 1
        if args.command == "value":
            day = _day(args.as_of)
            names = tickers or store.portfolio_tickers()
            if not args.stamp:
                print(json.dumps({t: valuation.line(store, t, day) for t in names}, indent=2))
                return 0
            stamped: list[dict[str, Any]] = []
            for t in names:
                issuer_id = store.issuer_id(t)
                plan = prebrief.schedule(store, t)
                for kind, verdicts in (
                    (loop.KIND, None),
                    (prebrief.KIND, plan.last_period if plan else None),
                ):
                    rows = store.artifacts_for(issuer_id, kind) if issuer_id is not None else []
                    if not rows:
                        stamped.append({"ticker": t, "kind": kind, "status": "none"})
                        continue
                    period = max(str(r["period_end"])[:10] for r in rows)
                    got = valuation.stamp(store, kind, t, period, day, verdicts)
                    stamped.append(
                        {
                            "ticker": t,
                            "kind": kind,
                            "period_end": period,
                            "saved": got.saved,
                            "artifact_id": got.artifact_id,
                            "failures": [asdict(f) for f in got.failures][:5],
                        }
                    )
            print(json.dumps(stamped, indent=2))
            return 0 if all(r.get("saved", True) for r in stamped) else 1
        if args.command == "portfolio":
            if args.verb == "sync":
                got = portfolio.sync(store, args.tracker, today=dt.date.today())
                print(json.dumps(got, indent=2))
                return 0 if got["status"] == "ok" else 1
            if args.verb == "show":
                held = portfolio.book(store)
                shown = {
                    "as_of": held["as_of"],
                    "weights_pct": {
                        t: round(float(r["value"]) * 100, 2) for t, r in held["weights"].items()
                    },
                    "posture": {k: r["value"] for k, r in held["posture"].items()},
                    "cash_need": portfolio.cash_need(),
                    "chip": portfolio.chip(store),
                }
                print(json.dumps(shown, indent=2))
                return 0
            day = dt.date.today().isoformat()
            export = portfolio.book_cma(
                store, on=day, n_paths=args.n_paths, seed=args.seed, t_df=args.t_df
            )
            if export is None:
                print("kernel: too little shared daily price history to simulate", file=sys.stderr)
                return 1
            portfolio.save_vol(store, export, day)
            if args.out:
                args.out.write_text(json.dumps(export, indent=2), "utf-8")
            print(portfolio.chip(store))
            return 0
        day = _day(args.as_of).isoformat()
        ticker = args.ticker.upper()
        if args.verb == "shared":
            if args.changes:
                store.begin()
                values = {k: float(v) for k, v in (c.split("=", 1) for c in args.changes)}
                dcf.set_shared(store, values, on=day, note=args.note)
                store.commit()
            print(json.dumps(dcf.shared_history(store), indent=2))
            return 0
        if args.verb == "reprice-all":
            store.begin()
            lines = dcf.reprice_all(store, on=day, save_runs=args.save)
            store.commit()
            print(json.dumps(lines, indent=2, default=str))
            return 0 if all(line["status"] != "failed" for line in lines) else 1
        if args.verb == "audit":
            print(json.dumps(dcf.audit(store, on=day), indent=2))
            return 0
        if not ticker:
            print("kernel: dcf needs --ticker", file=sys.stderr)
            return 2
        if args.verb == "set-basis":
            if args.basis is None:
                print("kernel: set-basis needs --basis gaap or ex_sbc", file=sys.stderr)
                return 2
            moved = dcf.set_basis(
                store, ticker, args.basis, args.reason, on=day, save_run=args.save
            )
            print(json.dumps(moved, indent=2))
            return 0
        if args.verb == "set-tier":
            if args.tier is None:
                print("kernel: set-tier needs --tier", file=sys.stderr)
                return 2
            chosen = dcf_tier.set_tier(store, ticker, args.tier, args.reason, save_run=args.save)
            print(json.dumps(chosen, indent=2))
            return 0
        if args.verb == "signoff":
            signed = dcf.signoff(store, ticker, args.reason, on=day, save_run=args.save)
            print(json.dumps(signed, indent=2))
            return 0
        if args.verb == "assume" and args.save:
            if args.path is None:
                print("kernel: assume --save needs --path (the reviewed proposal)", file=sys.stderr)
                return 2
            proposal: object = json.loads(args.path.read_text(encoding="utf-8"))
            if not isinstance(proposal, dict):
                print("kernel: the proposal file holds no JSON object", file=sys.stderr)
                return 2
            row = dcf_assume.save(store, ticker, cast(dict[str, Any], proposal), on=day)
            print(json.dumps(dcf.as_dict(row), indent=2, default=str))
            return 0
        if args.verb == "assume":
            if loop.in_protected_window():
                print(f"kernel: refused: {loop.PROTECTED}", file=sys.stderr)
                return 4
            shown = json.dumps(
                dcf_assume.propose(store, ticker, on=day, review=bool(args.review)), indent=2
            )
            if args.path is not None:
                args.path.write_text(shown, encoding="utf-8")
            print(shown)
            return 0
        if args.allow_jump and args.verb != "rebuild":
            print("kernel: --allow-jump is for dcf rebuild only", file=sys.stderr)
            return 2
        if args.verb in {"new", "edit", "rebuild"}:
            changes = dict(c.split("=", 1) for c in args.changes)
            if args.verb == "edit":
                got = dcf.edit(
                    store,
                    ticker,
                    changes,
                    on=day,
                    preview=args.preview,
                    reason=args.reason or None,
                    release=args.release,
                )
            elif args.verb == "new":
                got = dcf.new(store, ticker, changes, on=day, preview=args.preview)
            else:
                got = dcf.rebuild(
                    store,
                    ticker,
                    changes,
                    on=day,
                    preview=args.preview,
                    allow_jump=args.allow_jump,
                )
            if isinstance(got, dict):
                print(
                    json.dumps(
                        {k: got[k] for k in ("scenarios", "levers")}
                        | {"value": got["outputs"]["value_per_share"]}
                        | ({"source": got["source"]} if "source" in got else {}),
                        indent=2,
                    )
                )
                return 0
            row = got
        elif args.verb == "refresh":
            row = dcf.refresh(store, ticker, on=day)
        else:
            found = dcf.latest(store, ticker)
            if found is None:
                print(f"kernel: no DCF stored for {ticker}", file=sys.stderr)
                return 1
            row = found
            if args.verb == "check":
                return _dcf_check(store, row)
        print(json.dumps(dcf.as_dict(row), indent=2, default=str))
        return 0
    except (dcf.DcfError, gdrive.DriveError) as error:
        print(f"kernel: {error}", file=sys.stderr)
        return 1
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
