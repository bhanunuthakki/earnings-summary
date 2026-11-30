"""One-time copies from the legacy database at cutover (K8), read-only on legacy.

The kernel acquires its own sources; nothing here runs in the loop. Each copy is keyed by
the legacy row id (``legacy_ref`` or, for Ask conversations, a ``runs`` record), so a
second run copies nothing. The source file is opened ``mode=ro`` and no legacy code is
imported. Delete this module after the copies run on the host and K9 removes legacy.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from kernel import issuers, thesis
from kernel.store import KernelStore


def open_legacy_read_only(path: Path) -> sqlite3.Connection:
    """``mode=ro`` with a busy timeout: never writes, checkpoints or creates the file."""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = 1")
    return conn


def legacy_rows(conn: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    """Every row of one legacy owner table, oldest first."""
    if not table.isidentifier():
        raise ValueError(f"not a table name: {table!r}")
    return [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]


def legacy_dcf_latest(conn: sqlite3.Connection) -> list[int]:
    """The ids of the latest legacy ``dcf_runs`` rows, by ticker."""
    query = "SELECT id FROM dcf_runs WHERE is_latest = 1 ORDER BY ticker, id"
    return [int(row["id"]) for row in conn.execute(query)]


def legacy_dcf_run(conn: sqlite3.Connection, run_id: int) -> dict[str, Any] | None:
    """One legacy ``dcf_runs`` row with its parsed assumption snapshot and its recorded
    inputs by role (the market price, the global CAPM assumptions)."""
    row = conn.execute(
        "SELECT ticker, engine_version, npv_per_share, valuation_date, assumption_snapshot_json "
        "FROM dcf_runs WHERE id = ?",
        (run_id,),
    ).fetchone()
    if row is None:
        return None
    roles = {
        str(r["role"]): json.loads(r["detail_json"] or "{}")
        for r in conn.execute(
            "SELECT role, detail_json FROM dcf_run_inputs WHERE dcf_run_id = ?", (run_id,)
        )
    }
    return {
        "id": run_id,
        "ticker": str(row["ticker"]),
        "engine_version": str(row["engine_version"]),
        "npv_per_share": row["npv_per_share"],
        "valuation_date": str(row["valuation_date"] or "")[:10] or None,
        "snapshot": json.loads(row["assumption_snapshot_json"] or "{}"),
        "inputs": roles,
    }


def legacy_segments(conn: sqlite3.Connection, ids: Sequence[int]) -> dict[int, dict[str, Any]]:
    """Legacy transcript segments by id (the source turn of a legacy commitment)."""
    found: dict[int, dict[str, Any]] = {}
    for start in range(0, len(ids), 500):
        chunk = list(ids[start : start + 500])
        marks = ", ".join("?" for _ in chunk)
        query = (
            f"SELECT id, speaker, speaker_role, text FROM transcript_segments WHERE id IN ({marks})"  # nosec B608
        )
        found |= {int(row["id"]): dict(row) for row in conn.execute(query, chunk)}
    return found


def _iso(value: Any) -> str | None:
    """Legacy periods mix ``2026-06-30``, ``2026-06-30 00:00:00`` and ``...T00:00:00``."""
    text = str(value).strip() if value is not None else ""
    return text[:10] if len(text) >= 10 and text[4] == "-" else (text or None)


def _number(value: Any) -> float | None:
    try:
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


def _stamp() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def _own(store: KernelStore) -> bool:
    own = not store.in_transaction
    if own:
        store.begin()
    return own


# --- KPI history: thesis and tier-1 KPIs of the portfolio names (owner decision) -----------


def kpi_names(ticker: str, root: Path) -> set[str]:
    """The thesis-rule KPI names and tier-1 KPI names in the holdings file, lowercased."""
    owner = thesis.get(ticker, root)
    if owner is None:
        return set()
    names = {r.kpi_name for r in owner.rules.values() if r.kpi_name}
    for key, path in (
        ("tier_1_kpis", ("name",)),
        ("break_rules_soft", ("predicate", "params", "kpi_name")),
    ):
        for item in cast(list[object], owner.document.get(key) or []):
            found: object = item  # a prose soft rule is a string and names no KPI
            for step in path:
                found = (
                    cast(dict[str, object], found).get(step) if isinstance(found, dict) else None
                )
            if isinstance(found, str) and found:
                names.add(found)
    return {n.strip().lower() for n in names}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:60] or "kpi"


def _legacy_document(store: KernelStore, conn: sqlite3.Connection, doc_id: int) -> int | None:
    """The kernel row for one legacy source document. Its bytes are not copied; the hash and
    path stay on record (``bytes_status`` ``not_attempted``)."""
    ref = f"documents:{doc_id}"
    found = store.document_by_legacy_ref(ref)
    if found is not None:
        return int(found["id"])
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    if doc is None:
        return None
    return store.insert_one(
        "documents",
        {
            "issuer_id": store.ensure_issuer(str(doc["ticker"])),
            "source": doc["source_type"],
            "kind": f"legacy:{doc['doc_type']}",  # never a readout source kind
            "period_start": _iso(doc["period_start"]),
            "period_end": _iso(doc["period_end"]),
            "url": doc["source_url"],
            "accession": doc["accession_number"],
            "filed_at": doc["filing_date"],
            "fetched_at": doc["fetched_at"],
            "fetch_status": doc["fetch_status"],
            "sha256": doc["sha256"],
            "byte_size": doc["raw_bytes_size"],
            "source_path": doc["file_path"],
            "quality_tier": doc["source_quality_tier"],
            "legacy_ref": ref,
        },
    )


_KPI_QUERY = """
SELECT fact.*, context.status AS semantic_status, context.reason_code AS semantic_reason,
    context.metric_name_as_reported, context.source_value_text, context.accounting_basis,
    context.consolidation_scope, context.dimensions_json, context.unit_scale,
    context.reported_period_start, context.kpi_definition_revision_id, context.created_at
        AS context_at,
    (SELECT obs.method_version FROM fact_observation_revisions AS rev
        JOIN reported_observations AS obs ON obs.observation_id = rev.observation_id
        WHERE rev.fact_table = 'kpi_facts' AND rev.fact_row_id = fact.id
        ORDER BY rev.fact_revision DESC LIMIT 1) AS method_version,
    EXISTS (SELECT 1 FROM kpi_facts AS later WHERE later.supersedes_id = fact.id) AS superseded
FROM kpi_facts AS fact
LEFT JOIN kpi_fact_semantic_contexts AS context ON context.kpi_fact_id = fact.id
    AND NOT EXISTS (SELECT 1 FROM kpi_fact_semantic_contexts AS successor
        WHERE successor.supersedes_context_id = context.id)
WHERE fact.kpi_definition_id = ? ORDER BY fact.id
"""


# Owner admissions of legacy KPI candidates, by ticker: who decided and when. The carry
# admits such a candidate with reason ``owner_decision:<date>`` and one ``fact_decisions``
# row per fact, so the admission is on record and never silent.
OWNER_ADMITTED: dict[str, dict[str, str]] = {
    "GOOGL": {
        "decided_by": "owner",
        "decided_at": "2026-11-29",
        "rationale": "The owner admitted every legacy KPI candidate of this issuer at cutover.",
    },
}


def copy_kpis(
    store: KernelStore,
    legacy_db: Path,
    tickers: Sequence[str],
    root: Path,
    owner_admitted: Mapping[str, Mapping[str, str]] = OWNER_ADMITTED,
) -> dict[str, dict[str, int]]:
    """Copy the KPI history of ``tickers`` (their thesis and tier-1 KPIs) as kernel facts.

    A legacy definition becomes one kernel metric (``legacy_ref`` = its id); a fact keeps
    its period, value, unit, currency, scale, basis, scope, dimensions, management label
    and value text, excerpt, locator, extractor and its source document. Legacy admission
    stays the admission (the current semantic context is ``admitted``); any other row is a
    ``candidate`` with the legacy reason, and a superseded row stays ``superseded``. For a
    ticker in ``owner_admitted`` a candidate is admitted by that owner decision instead.
    """
    conn = open_legacy_read_only(legacy_db)
    report: dict[str, dict[str, int]] = {}
    own = _own(store)
    try:
        for ticker in [t.upper() for t in tickers]:
            wanted = kpi_names(ticker, root)
            aliases = {ticker, issuers.thesis_file(ticker)}
            marks = ", ".join("?" for _ in aliases)
            definitions = [
                row
                for row in conn.execute(
                    f"SELECT * FROM kpi_definitions WHERE upper(ticker) IN ({marks}) ORDER BY id",  # nosec B608
                    sorted(aliases),
                )
                if str(row["name"]).strip().lower() in wanted
            ]
            counts = report.setdefault(
                ticker, {"metrics": 0, "facts": 0, "admitted": 0, "owner_admitted": 0}
            )
            decision = owner_admitted.get(ticker)
            issuer_id = store.ensure_issuer(ticker)
            labels: set[str] = set()
            for definition in definitions:
                name = str(definition["name"]).strip()
                key = f"kpi:{ticker}:{_slug(name)}"
                if name.lower() in labels:  # a second definition of one name stays apart
                    key, name = f"{key}_{definition['id']}", f"{name} [legacy {definition['id']}]"
                labels.add(name.lower())
                store.ensure_metrics(
                    [
                        {
                            "key": key,
                            "issuer_id": issuer_id,
                            "family": "kpi",
                            "label": name,
                            "unit": definition["unit"],
                            "cadence": definition["reporting_cadence"],
                            "origin": "legacy_kpi_carry",
                            "notes": definition["notes"],
                            "legacy_ref": f"kpi_definitions:{definition['id']}",
                        }
                    ]
                )
                counts["metrics"] += 1
                ids: dict[int, int] = {}
                for row in conn.execute(_KPI_QUERY, (definition["id"],)):
                    ref = f"kpi_facts:{row['id']}"
                    done = store.fact_by_legacy_ref(ref)
                    if done is not None:
                        ids[int(row["id"])] = int(done["id"])
                        continue
                    fact = _kpi_row(store, conn, row, issuer_id, key, ids)
                    admit = decision if fact["status"] == "candidate" else None
                    legacy_reason = fact["reason_code"]
                    if admit is not None:
                        fact |= {
                            "status": "admitted",
                            "reason_code": f"owner_decision:{admit['decided_at']}",
                        }
                    ids[int(row["id"])] = store.insert_one("facts", fact)
                    counts["facts"] += 1
                    counts["admitted"] += _status(row)[0] == "admitted"
                    if admit is not None:
                        _record_admission(store, fact, ids[int(row["id"])], admit, legacy_reason)
                        counts["owner_admitted"] += 1
    except Exception:
        if own:
            store.rollback()
        raise
    finally:
        conn.close()
    if own:
        store.commit()
    return report


def _record_admission(
    store: KernelStore,
    fact: Mapping[str, Any],
    fact_id: int,
    decision: Mapping[str, str],
    legacy_reason: str | None,
) -> None:
    """One ``fact_decisions`` row: the owner admitted this carried candidate."""
    store.insert_one(
        "fact_decisions",
        {
            "issuer_id": fact["issuer_id"],
            "metric_key": fact["metric_key"],
            "period_end": fact["period_end"],
            "period_type": fact["period_type"],
            "action": "admit",
            "value": fact["value"],
            "unit": fact["unit"],
            "rationale": decision["rationale"],
            "status": "applied",
            "decided_by": decision["decided_by"],
            "decided_at": decision["decided_at"],
            "payload_json": json.dumps(
                {"fact_id": fact_id, "was": "candidate", "legacy_reason": legacy_reason}
            ),
            "legacy_ref": f"owner_admit:{fact['legacy_ref']}",
        },
    )


def _status(row: sqlite3.Row) -> tuple[str, str | None]:
    if row["superseded"]:
        return "superseded", "legacy_superseded"
    if row["semantic_status"] == "admitted":
        return "admitted", None
    return "candidate", f"legacy_semantic_{row['semantic_status'] or 'none'}"


def _kpi_row(
    store: KernelStore,
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    issuer_id: int,
    key: str,
    ids: dict[int, int],
) -> dict[str, Any]:
    value = _number(row["value"])
    status, reason = _status(row)
    derived = bool(row["computed_from"] or row["formula_id"])
    formula = row["formula_id"] and f"{row['formula_id']}@{row['formula_version'] or 1}"
    return {
        "issuer_id": issuer_id,
        "metric_key": key,
        "metric_def_version": row["kpi_definition_revision_id"],
        "period_start": _iso(row["reported_period_start"]),
        "period_end": _iso(row["period_end"]),
        "period_type": row["fiscal_period_type"],
        "dims_json": row["dimensions_json"] or "{}",
        "value": value,
        "text_value": None if value is not None else row["value"],
        "unit": row["unit"],
        "currency": row["currency"],
        "scale": row["unit_scale"],
        "basis": row["accounting_basis"],
        "scope": row["consolidation_scope"],
        "raw_label": row["metric_name_as_reported"],
        "raw_value_text": row["source_value_text"],
        "excerpt": row["source_excerpt"],
        "kind": "derived" if derived else "reported",
        "formula_id": formula,
        # Legacy inputs are legacy ids: kept as text, never read as kernel fact ids.
        "inputs_json": json.dumps(
            {
                "display": formula or "legacy derivation",
                "legacy_computed_from": row["computed_from"],
            }
        )
        if derived
        else None,
        "document_id": _legacy_document(store, conn, int(row["source_doc_id"]))
        if row["source_doc_id"] is not None
        else None,
        "locator_json": row["locator"],
        "extractor": row["extracted_by"],
        "extractor_version": row["method_version"],
        "confidence": row["confidence"],
        "captured_at": row["context_at"],
        "status": status,
        "reason_code": reason,
        "supersedes_id": ids.get(int(row["supersedes_id"])) if row["supersedes_id"] else None,
        "legacy_ref": f"kpi_facts:{row['id']}",
    }


# --- Ask conversations, report comments, business factors and ETF holdings ----------------


def copy_ask(store: KernelStore, legacy_db: Path) -> dict[str, int]:
    """Legacy Ask sessions as kernel conversations. A legacy answer was never checked by
    the kernel gate, so it keeps the role ``legacy_assistant`` and a follow-up never reads
    it as history; the owner's questions stay ``user`` turns."""
    conn = open_legacy_read_only(legacy_db)
    done = {
        ref
        for run in store.runs("carry_ask")
        for ref in json.loads(run["detail_json"] or "{}").get("sessions", [])
    }
    copied: list[str] = []
    turns = 0
    own = _own(store)  # one transaction: a failed copy leaves nothing half-copied
    try:
        for session in legacy_rows(conn, "ask_sessions"):
            if str(session["id"]) in done:
                continue
            rows = conn.execute(
                "SELECT role, text, citations_json, model FROM ask_turns WHERE session_id = ? "
                "ORDER BY id",
                (session["id"],),
            ).fetchall()
            scope = str(session["scope"] or "portfolio").upper()
            messages = [
                {
                    "role": "user" if r["role"] == "user" else "legacy_assistant",
                    "body": str(r["text"]),
                    "citations_json": json.dumps(
                        {
                            "legacy_session": session["id"],
                            "legacy_model": r["model"],
                            "legacy_citations": json.loads(r["citations_json"] or "null"),
                        }
                    ),
                }
                for r in rows
            ]
            if messages:
                store.add_conversation(scope, messages)
                copied.append(str(session["id"]))
                turns += len(messages)
        _record(store, "carry_ask", {"sessions": copied})
    except Exception:
        if own:
            store.rollback()
        raise
    finally:
        conn.close()
    if own:
        store.commit()
    return {"conversations": len(copied), "messages": turns}


def _record(store: KernelStore, job: str, detail: dict[str, Any]) -> None:
    own = _own(store)
    stamp = _stamp()
    store.insert_one(
        "runs",
        {
            "job": job,
            "started_at": stamp,
            "ended_at": stamp,
            "status": "ok",
            "detail_json": json.dumps(detail),
        },
    )
    if own:
        store.commit()


_COMMENT_STATUS = {"open": "open", "addressed": "resolved", "dismissed": "archived"}


def copy_comments(store: KernelStore, comments_dir: Path, legacy_db: Path | None) -> dict[str, int]:
    """Report comments (``data/report_comments/<TICKER>/<date>.json``) as journal rows. A
    comment legacy already mirrored into ``analyst_notes`` comes with the journal import."""
    mirrored: set[str] = set()
    if legacy_db is not None:
        conn = open_legacy_read_only(legacy_db)
        try:
            mirrored = {
                str(r[0])
                for r in conn.execute(
                    "SELECT source_ref FROM analyst_notes WHERE source = 'comment'"
                )
            }
        finally:
            conn.close()
    counts = {"copied": 0, "already_mirrored": 0}
    own = _own(store)
    for path in sorted(comments_dir.glob("*/*.json")):
        loaded: object = json.loads(path.read_text("utf-8"))
        payload = cast(dict[str, Any], loaded) if isinstance(loaded, dict) else {}
        ticker = str(payload.get("ticker") or path.parent.name).upper()
        for comment in cast(list[dict[str, Any]], payload.get("comments") or []):
            ref = f"{ticker}/{payload.get('report_date') or path.stem}/{comment.get('id')}"
            if ref in mirrored:
                counts["already_mirrored"] += 1
                continue
            if store.journal_by_legacy_ref(f"report_comments:{ref}") is not None:
                continue
            store.insert_one(
                "journal",
                {
                    "issuer_id": store.ensure_issuer(ticker),
                    "kind": "question"
                    if comment.get("intent") == "ask_question"
                    else "observation",
                    "body": str(comment.get("comment") or "(empty comment)"),
                    "created_at": str(comment.get("created_at") or ""),
                    "updated_at": comment.get("addressed_at"),
                    "status": _COMMENT_STATUS.get(str(comment.get("status")), "open"),
                    "author": "owner",
                    "detail_json": json.dumps(
                        {
                            k: comment.get(k)
                            for k in (
                                "anchor",
                                "selected_text",
                                "intent",
                                "resolution_note",
                                "follow_up_thread",
                            )
                        }
                        | {"report_date": payload.get("report_date"), "source": "report_comment"},
                        sort_keys=True,
                        default=str,
                    ),
                    "legacy_ref": f"report_comments:{ref}",
                },
            )
            counts["copied"] += 1
    if own:
        store.commit()
    return counts


_HOLDINGS = """
SELECT ticker, as_of_date, coalesce(constituent_ticker, name) AS holding, source, fetched_at,
    SUM(weight_pct) AS weight, SUM(shares_held) AS shares_held,
    SUM(market_value_usd) AS market_value_usd, MIN(rank_position) AS rank_position,
    COUNT(*) AS lines, MIN(name) AS name, MIN(constituent_ticker) AS constituent_ticker,
    MIN(sector) AS sector, MIN(asset_class) AS asset_class, MIN(country) AS country
FROM etf_holdings GROUP BY ticker, as_of_date, holding, source, fetched_at
ORDER BY ticker, as_of_date, rank_position
"""
_HOLDING_DETAIL = (
    "holding",
    "as_of_date",
    "fetched_at",
    "shares_held",
    "market_value_usd",
    "rank_position",
    "lines",
    "name",
    "constituent_ticker",
    "sector",
    "asset_class",
    "country",
)


def copy_series(store: KernelStore, legacy_db: Path) -> dict[str, int]:
    """Business-factor loadings and ETF holdings snapshots as dated ``weight`` series.

    Neither is company-reported: a loading is a model judgment (owner edits kept as the
    owner's), a holding is the fund's published weight. ETF collection is retired
    (``directives/etf_data.md``), so the stored snapshots are the only holdings source.
    """
    conn = open_legacy_read_only(legacy_db)
    stamp = _stamp()
    rows: list[dict[str, Any]] = []
    try:
        # The current loadings only (``is_latest``), one capture time per name, so the
        # kernel reads them as one refresh (``factors.current``).
        latest = conn.execute(
            "SELECT *, MAX(created_at) OVER (PARTITION BY ticker) AS refreshed_at "
            "FROM business_factor_exposures WHERE is_latest = 1 ORDER BY id"
        ).fetchall()
        for r in latest:
            day = str(r["refreshed_at"])[:10]
            rows.append(
                {
                    "series_key": f"factor:{str(r['ticker']).upper()}:{r['factor']}",
                    "ticker": str(r["ticker"]).upper(),
                    "kind": "weight",
                    "observed_on": day,
                    "period_end": None,
                    "value": _number(r["loading"]),
                    "unit": "loading",
                    "currency": None,
                    "publisher": "owner" if r["owner_edited"] else f"legacy:{r['provenance']}",
                    "detail_json": json.dumps(
                        {
                            "factor": r["factor"],
                            "rationale": r["rationale"],
                            "input_sha": r["input_sha"],
                            "created_at": r["created_at"],
                            "legacy_ref": f"business_factor_exposures:{r['id']}",
                        },
                        sort_keys=True,
                    ),
                    "captured_at": str(r["refreshed_at"]),
                    "supersedes_id": None,
                }
            )
        # A fund can list one holding on several lines (N-PORT lots): one row per holding
        # and date, its weight the sum of its lines.
        for r in conn.execute(_HOLDINGS):
            rows.append(
                {
                    "series_key": f"holding:{r['ticker']}:{r['holding']}",
                    "ticker": str(r["ticker"]).upper(),
                    "kind": "weight",
                    "observed_on": str(r["as_of_date"])[:10],
                    "period_end": str(r["as_of_date"])[:10],
                    "value": _number(r["weight"]),
                    "unit": "fraction",
                    "currency": None,
                    "publisher": str(r["source"]),
                    "detail_json": json.dumps(
                        {k: r[k] for k in _HOLDING_DETAIL},
                        sort_keys=True,
                    ),
                    "captured_at": str(r["fetched_at"] or stamp),
                    "supersedes_id": None,
                }
            )
    finally:
        conn.close()
    ids = store.add_series(rows)
    return {"rows": len(rows), "series_ids": len(set(ids))}


def copy_sweep(store: KernelStore, legacy_db: Path) -> dict[str, int]:
    """The legacy disclosure changes the owner was shown, as dismissable alerts: rows not
    dismissed that the thesis-materiality judge elevated (``restricts_measurement``, the only
    rows the ticker page rendered), for held names. The other rows were never elevated; they
    stay in the legacy archive. The sweep reruns its detectors on kernel sources."""
    conn = open_legacy_read_only(legacy_db)
    held = set(store.portfolio_tickers())
    counts = {"elevated": 0, "held": 0, "copied": 0}
    own = _own(store)
    try:
        for row in conn.execute(
            "SELECT * FROM disclosure_events WHERE status != 'dismissed' "
            "AND thesis_materiality = 'restricts_measurement' ORDER BY id"
        ):
            counts["elevated"] += 1
            ticker = str(row["ticker"]).upper()
            if ticker not in held:
                continue
            counts["held"] += 1
            issuer_id = store.ensure_issuer(ticker)
            kind = f"disclosure:{row['event_type']}"
            key = (
                f"Legacy disclosure change {row['id']} ({row['fiscal_period'] or ''} "
                f"{row['fiscal_year'] or ''}): {row['subject_label'] or row['subject']}."
            )
            if store.alert_exists(issuer_id, kind, key):
                continue
            quote = " ".join(str(row["evidence_quote"] or "").split())[:400]
            judged = row["thesis_materiality_rationale"] or ""
            store.insert_one(
                "alerts",
                {
                    "issuer_id": issuer_id,
                    "kind": kind,
                    "body": f'{key} Source text: "{quote}" Legacy judge: {judged}'.strip(),
                    "created_at": _iso(row["created_at"]) or _stamp(),
                },
            )
            counts["copied"] += 1
    except Exception:
        if own:
            store.rollback()
        raise
    finally:
        conn.close()
    if own:
        store.commit()
    return counts


# --- items the owner keeps or discards on /review (review.py) -------------------------------
# Each copy below runs only when the owner marks its item "keep" and presses apply. Discard
# leaves the rows in the legacy file, which is kept for good.


def owner_list_rows(legacy_db: Path) -> list[dict[str, Any]]:
    """The active legacy evaluation and watchlist rows, oldest first."""
    conn = open_legacy_read_only(legacy_db)
    try:
        return [
            row
            for row in legacy_rows(conn, "tracked_companies")
            if row.get("list_type") in {"evaluation", "watchlist"}
            and not row.get("archived_at")
            and row.get("ticker")
        ]
    finally:
        conn.close()


_NOT_CARRIED = {
    "consensus": "SELECT COUNT(*) AS n, COUNT(DISTINCT ticker) AS names, MIN(release_date) AS "
    "first, MAX(release_date) AS last FROM earnings_surprises",
    "peers": "SELECT COUNT(*) AS n, COUNT(DISTINCT scope_type || ':' || scope_key) AS names, "
    "MIN(as_of_date) AS first, MAX(as_of_date) AS last FROM comp_set_metrics_daily",
    "dcf_pre_0211": "SELECT COUNT(*) AS n, COUNT(DISTINCT ticker) AS names, MIN(valuation_date) "
    "AS first, MAX(valuation_date) AS last FROM dcf_runs WHERE engine_version = "
    "'legacy_pre_0211' AND is_latest = 1",
}


def not_carried(legacy_db: Path) -> dict[str, dict[str, Any]]:
    """Row counts and date ranges of the legacy data no carry copies unasked. A table the
    file lacks is left out."""
    conn = open_legacy_read_only(legacy_db)
    out: dict[str, dict[str, Any]] = {}
    try:
        for what, query in _NOT_CARRIED.items():
            try:
                row = conn.execute(query).fetchone()
            except sqlite3.OperationalError:
                continue
            out[what] = dict(row)
    finally:
        conn.close()
    return out


def copy_consensus(store: KernelStore, legacy_db: Path) -> dict[str, int]:
    """Legacy ``earnings_surprises`` as dated ``consensus`` series: per row, the EPS and the
    revenue estimate at the release date, with the actual, surprise, analyst count, source
    and legacy id. Keys ``legacy_consensus:<T>:eps_estimate`` and ``...:revenue_estimate``
    sit apart from the kernel's own ``consensus:`` keys, so no reader takes one for the other.
    """
    conn = open_legacy_read_only(legacy_db)
    rows: list[dict[str, Any]] = []
    refs: set[str] = set()
    try:
        for r in legacy_rows(conn, "earnings_surprises"):
            ticker = str(r["ticker"]).upper()
            for measure, unit in (("eps", "per_share"), ("revenue", "amount")):
                estimate = _number(r.get(f"{measure}_estimate"))
                if estimate is None:
                    continue
                refs.add(f"earnings_surprises:{r['id']}")
                detail = {
                    "class": "third_party_consensus",
                    "actual": _number(r.get(f"{measure}_actual")),
                    "surprise_pct": _number(r.get(f"{measure}_surprise_pct")),
                    "analysts": r.get(f"num_analysts_{measure}"),
                    "source_url": r.get("source_url"),
                    "fetched_at": r.get("fetched_at"),
                    "ingested_at": r.get("ingested_at"),
                    "source_observation_id": r.get("source_observation_id"),
                    "legacy_ref": f"earnings_surprises:{r['id']}",
                }
                rows.append(
                    {
                        "series_key": f"legacy_consensus:{ticker}:{measure}_estimate",
                        "ticker": ticker,
                        "kind": "consensus",
                        "observed_on": str(r["release_date"])[:10],
                        "period_end": None,  # legacy kept the release date, not the quarter
                        "value": estimate,
                        "unit": unit,
                        "currency": None,  # legacy did not record it
                        "publisher": f"legacy:{r['source_name']}",
                        "detail_json": json.dumps(detail, sort_keys=True, default=str),
                        "captured_at": str(r.get("fetched_at") or r.get("ingested_at") or ""),
                        "supersedes_id": None,
                    }
                )
    finally:
        conn.close()
    ids = store.add_series(rows)
    return {"legacy_rows": len(refs), "observations": len(rows), "series_ids": len(set(ids))}


PEER_SCOPE = "PEERS"  # the series ticker of an industry or sector median (not one issuer)


def copy_peers(store: KernelStore, legacy_db: Path) -> dict[str, int]:
    """Legacy peer comps (``comp_set_metrics_daily``) as dated ``valuation`` series, one key
    per scope, metric, statistic and method version, with member counts, coverage, flags and
    the legacy locator. A comparable set's rows carry its issuer as ticker; industry and
    sector rows carry ``PEERS``. The sets and their members are recorded once in a ``runs``
    row (``carry_peer_sets``)."""
    conn = open_legacy_read_only(legacy_db)
    rows: list[dict[str, Any]] = []
    try:
        sets = {str(r["comparable_set_id"]): r for r in legacy_rows(conn, "comparable_sets")}
        members: dict[str, list[dict[str, Any]]] = {}
        for m in legacy_rows(conn, "comparable_set_members"):
            members.setdefault(str(m.pop("comparable_set_id")), []).append(m)
        for r in conn.execute("SELECT * FROM comp_set_metrics_daily ORDER BY id"):
            scope, key, metric = str(r["scope_type"]), str(r["scope_key"]), str(r["metric"])
            owner = sets.get(key) if scope == "comparable_set" else None
            detail = {
                "scope_type": scope,
                "scope_key": key,
                "metric": metric,
                "stat_type": r["stat_type"],
                "n_members": r["n_members"],
                "n_valid": r["n_valid"],
                "coverage_pct": r["coverage_pct"],
                "method_version": r["method_version"],
                "method_flags": _json(r["method_flags"]),
                "locator": _json(r["locator"]),
                "legacy_ref": f"comp_set_metrics_daily:{r['id']}",
            }
            rows.append(
                {
                    "series_key": f"legacy_peer:{scope}:{key}:{metric}:{r['stat_type']}"
                    f":v{r['method_version']}",
                    "ticker": str(owner["ticker"]).upper() if owner else PEER_SCOPE,
                    "kind": "valuation",
                    "observed_on": str(r["as_of_date"])[:10],
                    "period_end": None,
                    "value": _number(r["value"]),
                    "unit": "ratio" if metric.endswith(("_yield_ttm", "_yoy")) else "multiple",
                    "currency": None,
                    "publisher": "legacy:comp_set_metrics_daily",
                    "detail_json": json.dumps(detail, sort_keys=True, default=str),
                    "captured_at": str(r["computed_at"]),
                    "supersedes_id": None,
                }
            )
    finally:
        conn.close()
    own = _own(store)
    ids = store.add_series(rows)
    if not any(run["status"] == "ok" for run in store.runs("carry_peer_sets")):
        sets_detail = {k: dict(v) | {"members": members.get(k, [])} for k, v in sets.items()}
        _record(store, "carry_peer_sets", {"comparable_sets": sets_detail})
    if own:
        store.commit()
    return {"legacy_rows": len(rows), "series_ids": len(set(ids)), "comparable_sets": len(sets)}


def copy_dcf_pre_0211(store: KernelStore, legacy_db: Path) -> dict[str, int]:
    """The latest legacy runs of the retired ``legacy_pre_0211`` engine as dated ``valuation``
    series (``legacy_dcf_pre_0211:<T>``): the stored value per share with the whole run row
    and its recorded inputs. Not ``dcf`` rows: no kernel engine rebuilds them, so one never
    stands as a name's current DCF."""
    conn = open_legacy_read_only(legacy_db)
    rows: list[dict[str, Any]] = []
    try:
        runs = conn.execute(
            "SELECT * FROM dcf_runs WHERE engine_version = 'legacy_pre_0211' AND is_latest = 1 "
            "ORDER BY ticker, id"
        ).fetchall()
        for r in runs:
            run = dict(r)
            for name in _DCF_JSON:
                run[name] = _json(run.get(name))
            inputs = [
                dict(i)
                for i in conn.execute(
                    "SELECT * FROM dcf_run_inputs WHERE dcf_run_id = ? ORDER BY id", (r["id"],)
                )
            ]
            ticker = str(r["ticker"]).upper()
            detail = {"legacy_ref": f"dcf_runs:{r['id']}", "run": run, "inputs": inputs}
            rows.append(
                {
                    "series_key": f"legacy_dcf_pre_0211:{ticker}",
                    "ticker": ticker,
                    "kind": "valuation",
                    "observed_on": str(r["valuation_date"])[:10],
                    "period_end": None,
                    "value": _number(r["npv_per_share"]),
                    "unit": "per_share",
                    "currency": r["currency"],
                    "publisher": "legacy:dcf_runs",
                    "detail_json": json.dumps(detail, sort_keys=True, default=str),
                    "captured_at": str(r["created_at"]),
                    "supersedes_id": None,
                }
            )
    finally:
        conn.close()
    ids = store.add_series(rows)
    return {"legacy_runs": len(rows), "series_ids": len(set(ids))}


_DCF_JSON = (
    "assumption_snapshot_json",
    "breakdown_json",
    "provenance_json",
    "revenue_growths_json",
)


def _json(text: Any) -> Any:
    """A legacy JSON column, parsed; text that is not JSON stays text."""
    if text in (None, ""):
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text
