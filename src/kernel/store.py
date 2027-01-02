"""The only module that runs SQL against the kernel database."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import re
import sqlite3
from collections.abc import Collection, Generator, Iterable, Mapping, Sequence
from importlib import resources
from pathlib import Path
from typing import Any, cast

from kernel.issuers import (
    OCC_RE,
    is_option_symbol,
    issuer_ticker,
    kernel_ticker,
    ticker_aliases,
)

FISCAL_WEEK_DAYS = 10  # a 52/53-week quarter ends up to a week from the calendar month end
# Documents dated by an event, not by the quarter they report: only their exact date counts.
_EVENT_KINDS = ("sec_insider_filing", "sec_proxy_statement", "sec_companyfacts_snapshot")
_COVER_SHARES = "fin:common_shares_outstanding"  # dated by the filing's cover, not by a quarter
MAX_REFUSAL_RETRIES = 3  # drafts the gate may refuse over one input before the job stops
REFUSAL_COOLDOWN = dt.timedelta(hours=24)  # between two of those drafts


def _today() -> str:
    return dt.datetime.now(dt.UTC).date().isoformat()


def _schema_sql() -> str:
    return resources.files("kernel").joinpath("schema.sql").read_text(encoding="utf-8")


def _statements(script: str) -> list[str]:
    """Split SQL into whole statements (a trigger body keeps its inner semicolons)."""
    out: list[str] = []
    current = ""
    for line in script.splitlines(keepends=True):
        if not current and line.lstrip().startswith("--"):
            continue
        current += line
        if sqlite3.complete_statement(current):
            out.append(current.strip())
            current = ""
    return out


def _schema_statements(table: str) -> list[str]:
    """The latest schema's statements that create ``table``, its indexes and triggers."""
    words = (f"TABLE {table} (", f"ON {table} (", f"ON {table}\n")
    return [s for s in _statements(_schema_sql()) if any(w in s for w in words)]


_V6_SERIES_COLUMNS = "    dividend REAL,\n    adj_close REAL,\n"  # v5 lacked them

# ``schema.sql`` creates the latest version. ``MIGRATIONS[n]`` moves a version n-1 file to
# version n; they run in order, in one transaction, after a backup (``kernel migrate``).
MIGRATIONS: dict[int, str] = {
    2: """
        DROP TABLE llm_calls;
        ALTER TABLE thesis_checks ADD COLUMN period_end TEXT;
        ALTER TABLE thesis_checks ADD COLUMN period_type TEXT;
        ALTER TABLE thesis_checks ADD COLUMN value REAL;
        ALTER TABLE thesis_checks ADD COLUMN thesis_sha256 TEXT;
    """,
    3: """
        ALTER TABLE journal ADD COLUMN status TEXT NOT NULL DEFAULT 'open';
        ALTER TABLE journal ADD COLUMN updated_at TEXT;
        ALTER TABLE journal ADD COLUMN ref_id INTEGER;
        ALTER TABLE journal ADD COLUMN detail_json TEXT;
        ALTER TABLE journal ADD COLUMN author TEXT NOT NULL DEFAULT 'owner';
    """,
    4: """
        CREATE TABLE owner_lists (
            issuer_id INTEGER NOT NULL REFERENCES issuers(id),
            list TEXT NOT NULL CHECK (list IN ('evaluation', 'watchlist')),
            added_at TEXT NOT NULL,
            note TEXT,
            author TEXT NOT NULL DEFAULT 'owner',
            legacy_ref TEXT UNIQUE,
            PRIMARY KEY (issuer_id, list)
        );
    """,
    # v5: `series` becomes the dated home of prices, consensus, FX, weights, valuation and DCF
    # runs. The v4 table was never written, so it is replaced, not copied.
    5: "DROP TABLE series;\n"
    + "\n".join(_schema_statements("series")).replace(_V6_SERIES_COLUMNS, ""),
    # v6: a daily close carries its ex-dividend amount and the publisher's adjusted close.
    6: """
        ALTER TABLE series ADD COLUMN dividend REAL;
        ALTER TABLE series ADD COLUMN adj_close REAL;
    """,
    # v7: typed append-only `decisions` table; migrate and merge real historical decisions and
    # open target-weight intents out of `journal`, purging noise rows.
    7: "\n".join(_schema_statements("decisions")),
    # v8: one artifact per evidence hash and one verdict per thesis slot, stored with its rule's
    # threshold. ``_migrate_v8`` does all of it: the repeated rows must go before the unique
    # indexes can be built.
    8: "",
    # v9: the look-ups by document, accession, URL and job no longer read their whole table.
    9: """
        CREATE INDEX IF NOT EXISTS documents_accession ON documents (accession);
        CREATE INDEX IF NOT EXISTS documents_url ON documents (url);
        CREATE INDEX IF NOT EXISTS facts_document ON facts (document_id);
        CREATE INDEX IF NOT EXISTS runs_job ON runs (job, id);
    """,
    # v10: dedicated append-only `guidance` table with typed accounting_basis, fx_basis,
    # segment_dim, and target_span; backfills existing admitted claim:* facts.
    10: "\n".join(_schema_statements("guidance")),
}
SCHEMA_VERSION = max(MIGRATIONS)
# A filing split again by a newer section parser keeps its earlier ``filing_section``
# passages (readouts cite them by id); a read by document or a search sees only the newest
# split: the extractor of the document's last section passage.
CURRENT = (
    "(passage.kind != 'filing_section' OR json_extract(passage.locator_json, '$.extractor') IS "
    "(SELECT json_extract(s.locator_json, '$.extractor') FROM passages AS s "
    "WHERE s.document_id = passage.document_id AND s.kind = 'filing_section' "
    "ORDER BY s.id DESC LIMIT 1))"
)


class SchemaVersionError(RuntimeError):
    """The file's schema version is not the one this code runs."""


BUSY_SECONDS = 30.0  # the loop, the reader and a CLI command may write the same file


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path.resolve().as_uri(), uri=True, timeout=BUSY_SECONDS)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {int(BUSY_SECONDS * 1000)}")
    return conn


def _live(conn: sqlite3.Connection) -> None:
    """Write-ahead logging, so readers never wait for the loop's writes (kept in the file)."""
    conn.execute("PRAGMA journal_mode = WAL")


def file_version(path: Path) -> int:
    conn = _connect(path)
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


def migrate(path: Path) -> list[int]:
    """Apply the pending migrations in order and return their versions.

    Refuse a file newer than this code or older than the first migration's base.
    The caller takes a backup first.
    """
    version = file_version(path)
    if version > SCHEMA_VERSION or version < min(MIGRATIONS) - 1:
        raise SchemaVersionError(
            f"kernel schema version {version} is unknown to this code (knows "
            f"{min(MIGRATIONS) - 1}-{SCHEMA_VERSION})"
        )
    pending = [n for n in sorted(MIGRATIONS) if n > version]
    conn = _connect(path)
    try:
        conn.execute("BEGIN")
        for number in pending:
            if number == 10:
                exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'guidance'"
                ).fetchone()
                if exists is None:
                    for statement in _statements(MIGRATIONS[number]):
                        conn.execute(statement)
                _migrate_v10(conn)
            else:
                for statement in _statements(MIGRATIONS[number]):
                    conn.execute(statement)
                if number == 7:
                    _migrate_v7(conn)
                if number == 8:
                    _migrate_v8(conn)
            conn.execute(f"PRAGMA user_version = {number}")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()
    return pending


_RESOLVE_SELECT = (
    "SELECT fact.*, metric.label AS metric_label, doc.source AS doc_source, "
    "doc.kind AS doc_kind, doc.filed_at AS doc_filed_at, doc.fetched_at AS doc_fetched_at "
    "FROM facts AS fact JOIN metrics AS metric ON metric.key = fact.metric_key "
    "LEFT JOIN documents AS doc ON doc.id = fact.document_id "
)


class KernelStore:
    """A single-writer handle on one kernel database file."""

    def __init__(self, conn: sqlite3.Connection, path: Path) -> None:
        self.conn = conn
        self.path = path
        self._columns: dict[str, tuple[str, ...]] = {}
        self._ends: dict[int, tuple[tuple[str, int], ...]] = {}  # see ``fiscal_ends``
        self._ends_at: tuple[int, int, str] | None = None

    @property
    def blobs(self) -> Path:
        """Source bytes, one file per sha256, beside the database."""
        return self.path.with_name(self.path.name + ".blobs")

    def blob(self, sha256: str) -> Path:
        return self.blobs / sha256

    @classmethod
    def create(cls, path: Path) -> KernelStore:
        """Create a new kernel database. Refuse to touch an existing file."""
        if path.exists():
            raise FileExistsError(f"kernel database already exists: {path}")
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = _connect(path)
        conn.executescript(_schema_sql())
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.commit()
        _live(conn)
        return cls(conn, path)

    @classmethod
    def open(cls, path: Path, *, any_version: bool = False) -> KernelStore:
        """Open a file at exactly this code's schema version; any other version is refused.

        ``any_version`` is for backup and restore only, which copy a file as it is (and leave
        its journal mode alone, so a backup's bytes never change).
        """
        if not path.exists():
            raise FileNotFoundError(f"kernel database not found: {path}")
        conn = _connect(path)
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version != SCHEMA_VERSION and not any_version:
            conn.close()
            hint = (
                "back it up, then run `python -m kernel migrate`"
                if min(MIGRATIONS) - 1 <= version < SCHEMA_VERSION
                else "this code does not know that version"
            )
            raise SchemaVersionError(
                f"kernel schema version {version}, this code runs {SCHEMA_VERSION}: {hint}"
            )
        conn.execute("PRAGMA foreign_keys = ON")
        if not any_version:
            _live(conn)
        return cls(conn, path)

    @property
    def version(self) -> int:
        return int(self.conn.execute("PRAGMA user_version").fetchone()[0])

    def backup_to(self, target: Path) -> None:
        """A consistent copy through the SQLite backup API (safe while others write). The copy
        is one self-contained file: rollback journal, no ``-wal`` beside it."""
        out = sqlite3.connect(target.resolve().as_uri(), uri=True)
        try:
            self.conn.backup(out)
            out.execute("PRAGMA journal_mode = DELETE")
        finally:
            out.close()

    def counts(self) -> dict[str, int]:
        """Row counts of every table a restore must reproduce. The full-text index is left out:
        it is derived from ``passages``."""
        virtual = [
            str(row[0])
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND sql LIKE 'CREATE VIRTUAL%'"
            )
        ]
        tables = [
            str(row[0])
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
                "ORDER BY name"
            )
            if not any(str(row[0]).startswith(v) for v in virtual)
        ]
        return {
            table: int(self.conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])  # nosec B608
            for table in tables
        }

    def columns(self, table: str) -> tuple[str, ...]:
        if table not in self._columns:
            names = tuple(str(row[1]) for row in self.conn.execute(f'PRAGMA table_info("{table}")'))
            if not names:
                raise KeyError(f"unknown kernel table: {table}")
            self._columns[table] = names
        return self._columns[table]

    def insert_rows(self, table: str, rows: Iterable[Mapping[str, Any]]) -> int:
        """Insert rows inside the caller's transaction. Unknown keys fail closed."""
        allowed = set(self.columns(table))
        count = 0
        batch: list[tuple[Any, ...]] = []
        keys: tuple[str, ...] | None = None
        sql = ""
        for row in rows:
            row_keys = tuple(row)
            if keys is None:
                unknown = set(row_keys) - allowed
                if unknown:
                    raise KeyError(f"{table}: unknown columns {sorted(unknown)}")
                keys = row_keys
                placeholders = ", ".join("?" for _ in keys)
                sql = f'INSERT INTO "{table}" ({", ".join(keys)}) VALUES ({placeholders})'
            elif row_keys != keys:
                raise KeyError(f"{table}: rows must share one column order")
            batch.append(tuple(row[key] for key in keys))
            if len(batch) >= 5000:
                self.conn.executemany(sql, batch)
                count += len(batch)
                batch.clear()
        if batch:
            self.conn.executemany(sql, batch)
            count += len(batch)
        return count

    @property
    def in_transaction(self) -> bool:
        return self.conn.in_transaction

    def begin(self) -> None:
        """Take the write lock now, waiting ``BUSY_SECONDS`` for another writer. A plain ``BEGIN``
        that reads and then writes fails at once when another connection wrote in between."""
        self.conn.execute("BEGIN IMMEDIATE")

    def commit(self) -> None:
        self.conn.commit()

    @contextlib.contextmanager
    def autocommit(self) -> Generator[None]:
        """Outside an explicit ``begin`` each statement commits at once, so a step that fetches
        over the network between writes never holds the write lock across a fetch."""
        if self.in_transaction:
            raise RuntimeError("autocommit needs no open transaction")
        previous = self.conn.isolation_level
        self.conn.isolation_level = None
        try:
            yield
        finally:
            if self.conn.in_transaction:  # a failure inside an explicit begin
                self.rollback()
            self.conn.isolation_level = previous

    def rollback(self) -> None:
        self.conn.rollback()
        self._ends_at = None  # ``total_changes`` does not go back

    def savepoint(self, name: str) -> None:
        self.conn.execute(f"SAVEPOINT {name}")

    def release_savepoint(self, name: str) -> None:
        self.conn.execute(f"RELEASE SAVEPOINT {name}")

    def rollback_to(self, name: str) -> None:
        self.conn.execute(f"ROLLBACK TO SAVEPOINT {name}")
        self.conn.execute(f"RELEASE SAVEPOINT {name}")
        self._ends_at = None  # ``total_changes`` does not go back

    def check(self) -> list[str]:
        """Return integrity and foreign-key problems; an empty list means clean."""
        problems = [
            str(row[0])
            for row in self.conn.execute("PRAGMA integrity_check")
            if str(row[0]) != "ok"
        ]
        problems += [
            f"foreign key: {row[0]} rowid {row[1]} -> {row[2]}"
            for row in self.conn.execute("PRAGMA foreign_key_check")
        ]
        return problems

    # ------------------------------------------------------------ read queries

    def issuer_id(self, ticker: str) -> int | None:
        """The issuer's id; a share-class alias (GOOG) reads as the kernel's ticker (GOOGL)."""
        row = self.conn.execute(
            "SELECT id FROM issuers WHERE ticker = ?", (kernel_ticker(ticker),)
        ).fetchone()
        return int(row["id"]) if row else None

    def ticker(self, issuer_id: int) -> str:
        row = self.conn.execute("SELECT ticker FROM issuers WHERE id = ?", (issuer_id,)).fetchone()
        return str(row["ticker"])

    def issuer_name(self, issuer_id: int) -> str | None:
        """The issuer's name; None when none is held."""
        row = self.conn.execute("SELECT name FROM issuers WHERE id = ?", (issuer_id,)).fetchone()
        return str(row["name"]) if row and row["name"] else None

    def metric_keys(self, issuer_id: int, name: str) -> list[str]:
        """Keys whose key equals ``name``, or whose label matches it for this issuer."""
        rows = self.conn.execute(
            "SELECT key FROM metrics WHERE key = ? OR (lower(label) = lower(?) "
            "AND (issuer_id = ? OR family = 'financial')) ORDER BY key",
            (name, name, issuer_id),
        )
        return [str(row["key"]) for row in rows]

    def admitted_facts(self, issuer_id: int, metric_keys: Sequence[str]) -> list[sqlite3.Row]:
        """Admitted facts for an issuer and metrics, with the document fields resolution ranks on.
        ``+status`` keeps SQLite off the ``facts_status`` index: nearly every fact is admitted,
        so that index reads the whole table for one issuer's rows."""
        if not metric_keys:
            return []
        marks = ", ".join("?" for _ in metric_keys)
        return self.conn.execute(
            _RESOLVE_SELECT  # nosec B608
            + f"WHERE fact.issuer_id = ? AND fact.metric_key IN ({marks}) "
            "AND +fact.status = 'admitted' ORDER BY fact.id",
            (issuer_id, *metric_keys),
        ).fetchall()

    def resolution_rows(self, ids: Sequence[int]) -> list[sqlite3.Row]:
        """Facts by id in the ``admitted_facts`` shape, whatever their status (an owner pick)."""
        if not ids:
            return []
        marks = ", ".join("?" for _ in ids)
        return self.conn.execute(
            _RESOLVE_SELECT + f"WHERE fact.id IN ({marks}) ORDER BY fact.id",  # nosec B608
            list(ids),
        ).fetchall()

    def fact_decisions(self, issuer_id: int) -> list[sqlite3.Row]:
        """Every owner fact decision of an issuer (kernel and carried), oldest first."""
        return self.conn.execute(
            "SELECT * FROM fact_decisions WHERE issuer_id = ? ORDER BY id", (issuer_id,)
        ).fetchall()

    def fact_decision_by_legacy_ref(self, legacy_ref: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM fact_decisions WHERE legacy_ref = ?", (legacy_ref,)
        ).fetchone()

    def retire_fact_decision(self, decision_id: int, at: str) -> None:
        self.conn.execute(
            "UPDATE fact_decisions SET status = 'retired', retired_at = ? "
            "WHERE id = ? AND retired_at IS NULL",
            (at, decision_id),
        )

    def index_passages(self, document_id: int | None = None, *, after: int = 0) -> int:
        """Add passages to the search index: all of them, or one document's (past ``after``)."""
        self.conn.execute(
            "INSERT INTO passages_fts (rowid, text) SELECT id, text FROM passages "
            "WHERE (? IS NULL OR document_id = ?) AND id > ?",
            (document_id, document_id, after),
        )
        return int(self.conn.execute("SELECT COUNT(*) FROM passages").fetchone()[0])

    def documents_by_id(self, ids: Sequence[int]) -> list[sqlite3.Row]:
        marks = ", ".join("?" for _ in ids)
        return self.conn.execute(
            f"SELECT * FROM documents WHERE id IN ({marks})",  # nosec B608
            list(ids),
        ).fetchall()

    def search_passages(
        self,
        match: str,
        *,
        issuer_id: int | None = None,
        limit: int = 20,
        decks: bool | None = None,
    ) -> list[sqlite3.Row]:
        """FTS5 search. ``match`` must already be a safe FTS5 expression. ``decks`` keeps only
        slide-deck passages, or none of them."""
        return self.conn.execute(
            "SELECT passage.*, doc.issuer_id, doc.kind AS doc_kind, doc.period_end AS doc_period_end "
            "FROM passages_fts JOIN passages AS passage ON passage.id = passages_fts.rowid "
            "JOIN documents AS doc ON doc.id = passage.document_id "
            f"WHERE passages_fts MATCH ? AND (? IS NULL OR doc.issuer_id = ?) AND {CURRENT} "
            "AND (? IS NULL OR (doc.kind IN ('ir_presentation', 'legacy:ir_presentation')) = ?) "
            "ORDER BY passages_fts.rank LIMIT ?",
            (match, issuer_id, issuer_id, decks, decks, limit),
        ).fetchall()

    def search_issuer_passages(
        self, match: str, issuer_id: int, first: str, last: str, limit: int = 3
    ) -> list[sqlite3.Row]:
        """FTS5 search in one issuer's documents for periods ending ``first``..``last``,
        newest first. ``match`` must already be a safe FTS5 expression."""
        return self.conn.execute(
            "SELECT passage.*, doc.kind AS doc_kind, substr(doc.period_end, 1, 10) AS doc_period_end "
            "FROM passages_fts JOIN passages AS passage ON passage.id = passages_fts.rowid "
            "JOIN documents AS doc ON doc.id = passage.document_id "
            f"WHERE passages_fts MATCH ? AND doc.issuer_id = ? AND {CURRENT} "
            "AND substr(doc.period_end, 1, 10) BETWEEN ? AND ? "
            "ORDER BY doc.period_end DESC, passages_fts.rank LIMIT ?",
            (match, issuer_id, first, last, limit),
        ).fetchall()

    def quarter_ends(self, issuer_id: int, as_of: str | None = None) -> list[tuple[str, int]]:
        """(period end, admitted fact count) of an issuer's single-quarter facts, newest first.
        A date after ``as_of`` (today, UTC) is guidance, not a quarter that ended. A fact the
        owner rejected (as ``facts.owner_decisions`` reads it) and the share count on a filing's
        cover, dated near the filing, make no quarter end."""
        return [
            (str(row[0]), int(row[1]))
            for row in self.conn.execute(
                "SELECT substr(period_end, 1, 10) AS day, COUNT(*) FROM facts "
                "WHERE issuer_id = ? AND +status = 'admitted' AND period_type LIKE 'Q%' "
                "AND metric_key != ? AND substr(period_end, 1, 10) <= ? AND id NOT IN "
                "(SELECT COALESCE(json_extract(CASE WHEN json_valid(payload_json) "
                "THEN payload_json END, '$.fact_id'), 0) FROM fact_decisions "
                "WHERE issuer_id = ? AND action = 'reject' AND retired_at IS NULL) "
                "GROUP BY day ORDER BY day DESC",
                (issuer_id, _COVER_SHARES, as_of or _today(), issuer_id),
            )
        ]

    def fiscal_ends(self, issuer_id: int) -> tuple[tuple[str, int], ...]:
        """``quarter_ends``, kept until this or another connection changes the file or the day
        turns: every fact read asks for it."""
        others = int(self.conn.execute("PRAGMA data_version").fetchone()[0])
        if self._ends_at != (now := (self.conn.total_changes, others, _today())):
            self._ends_at = now
            self._ends.clear()
        if issuer_id not in self._ends:
            self._ends[issuer_id] = tuple(self.quarter_ends(issuer_id))
        return self._ends[issuer_id]

    def passages(
        self, *, ids: Sequence[int] = (), document_id: int | None = None
    ) -> list[sqlite3.Row]:
        """By ``ids``, any passage; by document, its current ones (see ``CURRENT``)."""
        if document_id is not None:
            return self.conn.execute(
                f"SELECT * FROM passages AS passage WHERE document_id = ? AND {CURRENT} "  # nosec B608
                "ORDER BY id",
                (document_id,),
            ).fetchall()
        if not ids:
            return []
        marks = ", ".join("?" for _ in ids)
        return self.conn.execute(
            f"SELECT * FROM passages WHERE id IN ({marks}) ORDER BY id",  # nosec B608
            list(ids),
        ).fetchall()

    def issuer_passage_ids(self, issuer_id: int, ids: Sequence[int]) -> set[int]:
        """Subset of ``ids`` whose passage belongs to a document of ``issuer_id``."""
        if not ids:
            return set()
        marks = ", ".join("?" for _ in ids)
        rows = self.conn.execute(
            f"SELECT p.id FROM passages AS p JOIN documents AS d ON d.id = p.document_id "  # nosec B608
            f"WHERE d.issuer_id = ? AND p.id IN ({marks})",
            (issuer_id, *ids),
        ).fetchall()
        return {int(r["id"]) for r in rows}

    def documents(self, *, issuer_id: int, kinds: Sequence[str] = ()) -> list[sqlite3.Row]:
        marks = ", ".join("?" for _ in kinds)
        kind_filter = f"AND kind IN ({marks}) " if kinds else ""
        return self.conn.execute(
            f"SELECT * FROM documents WHERE issuer_id = ? {kind_filter}"  # nosec B608
            "ORDER BY period_end DESC, id DESC",
            (issuer_id, *kinds),
        ).fetchall()

    def facts_by_id(self, ids: Sequence[int]) -> list[sqlite3.Row]:
        if not ids:
            return []
        marks = ", ".join("?" for _ in ids)
        return self.conn.execute(
            "SELECT fact.*, metric.label AS metric_label FROM facts AS fact "  # nosec B608
            f"JOIN metrics AS metric ON metric.key = fact.metric_key WHERE fact.id IN ({marks})",
            list(ids),
        ).fetchall()

    def guidance_rows(
        self,
        issuer_id: int,
        *,
        status: str | None = "active",
        as_of: str | None = None,
    ) -> list[sqlite3.Row]:
        """Guidance rows for an issuer, joined with source document kind, newest first."""
        clauses = ["g.issuer_id = ?"]
        params: list[Any] = [issuer_id]
        if status is not None:
            clauses.append("g.status = ?")
            params.append(status)
        if as_of is not None:
            day = as_of[:10]
            clauses.append(
                "(g.made_period_end <= ? AND (g.made_at IS NULL OR substr(g.made_at, 1, 10) <= ?))"
            )
            params.extend([day, day])
        where = " AND ".join(clauses)
        return self.conn.execute(
            "SELECT g.*, doc.kind AS doc_kind, doc.source AS doc_source, fact.status AS fact_status "
            "FROM guidance AS g LEFT JOIN documents AS doc ON doc.id = g.document_id "
            "LEFT JOIN facts AS fact ON fact.id = g.fact_id "
            f"WHERE {where} ORDER BY g.made_period_end DESC, g.id DESC",  # nosec B608
            params,
        ).fetchall()

    def artifact(
        self, *, kind: str, issuer_id: int, period_end: str, input_sha256: str | None = None
    ) -> sqlite3.Row | None:
        """The latest artifact for a slot, or the one built from exactly ``input_sha256``."""
        return self.conn.execute(
            "SELECT * FROM artifacts WHERE kind = ? AND issuer_id = ? AND period_end = ? "
            "AND (? IS NULL OR input_sha256 = ?) ORDER BY id DESC LIMIT 1",
            (kind, issuer_id, period_end, input_sha256, input_sha256),
        ).fetchone()

    # ---------------------------------------------------------- acquire writes

    def ensure_issuer(self, ticker: str, *, list_type: str | None = None) -> int:
        """The issuer's id, created when new; a share-class alias lands on the kernel's ticker.
        An option contract is never an issuer: ``ValueError``."""
        ticker = issuer_ticker(ticker)
        self.conn.execute("INSERT OR IGNORE INTO issuers (ticker) VALUES (?)", (ticker,))
        if list_type is not None:
            self.conn.execute(
                "UPDATE issuers SET list_type = ? WHERE ticker = ?", (list_type, ticker)
            )
        issuer_id = self.issuer_id(ticker)
        assert issuer_id is not None
        return issuer_id

    def set_issuer_name(self, issuer_id: int, name: str, *, overwrite: bool = False) -> bool:
        """The issuer's name when none is held, or in place of it with ``overwrite`` (SEC's own
        index). A blank name is ignored. True when written."""
        name = name.strip()
        row = self.conn.execute("SELECT name FROM issuers WHERE id = ?", (issuer_id,)).fetchone()
        held = str(row["name"] or "").strip() if row else ""
        if row is None or not name or name == held or (held and not overwrite):
            return False
        own = not self.in_transaction
        if own:
            self.begin()
        self.conn.execute("UPDATE issuers SET name = ? WHERE id = ?", (name, issuer_id))
        if own:
            self.commit()
        return True

    def issuer_names(self) -> dict[int, str]:
        """Stored display names keyed by issuer id; an issuer with none is left out."""
        rows = self.conn.execute(
            "SELECT id, name FROM issuers WHERE name IS NOT NULL AND TRIM(name) != ''"
        ).fetchall()
        return {int(r["id"]): str(r["name"]).strip() for r in rows}

    def document_by_sha(self, issuer_id: int, sha256: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM documents WHERE issuer_id = ? AND sha256 = ? ORDER BY id LIMIT 1",
            (issuer_id, sha256),
        ).fetchone()

    def document_by_url(self, url: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM documents WHERE url = ? ORDER BY id LIMIT 1", (url,)
        ).fetchone()

    def document_by_accession(self, accession: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM documents WHERE accession = ? ORDER BY id LIMIT 1", (accession,)
        ).fetchone()

    def document_by_legacy_ref(self, legacy_ref: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM documents WHERE legacy_ref = ?", (legacy_ref,)
        ).fetchone()

    def portfolio_tickers(self) -> list[str]:
        return [
            str(row["ticker"])
            for row in self.conn.execute(
                "SELECT ticker FROM issuers WHERE list_type = 'portfolio' ORDER BY ticker"
            )
        ]

    def period_documents(self, issuer_id: int, period_end: str) -> list[sqlite3.Row]:
        """The documents of the fiscal quarter that ends at ``period_end``. A 52/53-week filer's
        release (dated 10-31) and filing (dated 11-01) are one quarter's documents."""
        day, week = dt.date.fromisoformat(period_end[:10]), dt.timedelta(days=FISCAL_WEEK_DAYS)
        marks = ", ".join("?" for _ in _EVENT_KINDS)
        return self.conn.execute(
            "SELECT * FROM documents WHERE issuer_id = ? AND (substr(period_end, 1, 10) = ? "
            f"OR (kind NOT IN ({marks}) AND substr(period_end, 1, 10) BETWEEN ? AND ?)) "  # nosec B608
            "ORDER BY id",
            (
                issuer_id,
                day.isoformat(),
                *_EVENT_KINDS,
                (day - week).isoformat(),
                (day + week).isoformat(),
            ),
        ).fetchall()

    def artifacts_for(self, issuer_id: int, kind: str) -> list[sqlite3.Row]:
        """An issuer's artifacts of one kind: the newest quarter first, and in a quarter the
        newest version first, so a late backfill of an old quarter never leads."""
        return self.conn.execute(
            "SELECT id, period_end, created_at, input_sha256, supersedes_id FROM artifacts "
            "WHERE issuer_id = ? AND kind = ? ORDER BY period_end DESC, id DESC",
            (issuer_id, kind),
        ).fetchall()

    def artifact_tickers(self, kind: str) -> list[str]:
        return [
            str(row["ticker"])
            for row in self.conn.execute(
                "SELECT DISTINCT i.ticker FROM artifacts a JOIN issuers i ON i.id = a.issuer_id "
                "WHERE a.kind = ? ORDER BY i.ticker",
                (kind,),
            )
        ]

    def finish_run(self, run_id: int, *, status: str, ended_at: str, detail_json: str) -> None:
        self.conn.execute(
            "UPDATE runs SET status = ?, ended_at = ?, detail_json = ? WHERE id = ?",
            (status, ended_at, detail_json, run_id),
        )

    def refusal_attempts(self, job: str, input_sha256: str, gate: str) -> tuple[int, str | None]:
        """How many drafts of ``job`` this gate refused over exactly this input, and when it
        refused the last one. ``gate`` names the gate, the prompt and the model, so a change of
        any of them starts again."""
        row = self.conn.execute(
            "SELECT COUNT(*), MAX(started_at) FROM runs WHERE job = ? AND status = 'refused' "
            "AND json_extract(detail_json, '$.input_sha256') = ? "
            "AND json_extract(detail_json, '$.gate') = ?",
            (job, input_sha256, gate),
        ).fetchone()
        return int(row[0]), None if row[1] is None else str(row[1])

    def refused(
        self, job: str, input_sha256: str, gate: str, *, now: dt.datetime | None = None
    ) -> bool:
        """True while ``job`` must not be drafted again over this input: the last refusal is
        less than ``REFUSAL_COOLDOWN`` old, or ``MAX_REFUSAL_RETRIES`` drafts were refused."""
        count, last = self.refusal_attempts(job, input_sha256, gate)
        if last is None or count >= MAX_REFUSAL_RETRIES:
            return last is not None
        at = dt.datetime.fromisoformat(last)
        at = at if at.tzinfo else at.replace(tzinfo=dt.UTC)
        return (now or dt.datetime.now(dt.UTC)) - at < REFUSAL_COOLDOWN

    def refusals(self, job: str, kind: str) -> list[sqlite3.Row]:
        """The latest refused ``job`` draft per issuer and period with no ``kind`` artifact saved
        since: the version shown for that period is older than its evidence, or missing."""
        return self.conn.execute(
            "WITH refused AS (SELECT started_at, json_extract(detail_json, '$.ticker') AS ticker, "
            "json_extract(detail_json, '$.period_end') AS period_end, "
            "json_extract(detail_json, '$.failures') AS failures, MAX(id) AS id "
            "FROM runs WHERE job = ? AND status = 'refused' GROUP BY 2, 3) "
            "SELECT refused.* FROM refused JOIN issuers i ON i.ticker = refused.ticker "
            "WHERE NOT EXISTS (SELECT 1 FROM artifacts a WHERE a.issuer_id = i.id AND a.kind = ? "
            "AND substr(a.period_end, 1, 10) = substr(refused.period_end, 1, 10) "
            "AND a.created_at > refused.started_at) ORDER BY refused.ticker, refused.period_end",
            (job, kind),
        ).fetchall()

    def insert_one(self, table: str, row: Mapping[str, Any]) -> int:
        """Insert one row and return its id."""
        self.insert_rows(table, [row])
        return int(self.conn.execute("SELECT last_insert_rowid()").fetchone()[0])

    def ensure_metrics(self, rows: Sequence[Mapping[str, Any]]) -> None:
        for row in rows:
            keys = tuple(row)
            self.conn.execute(
                f"INSERT OR IGNORE INTO metrics ({', '.join(keys)}) "  # nosec B608
                f"VALUES ({', '.join('?' for _ in keys)})",
                tuple(row[key] for key in keys),
            )

    def fact_count(self, document_id: int, extractor: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM facts WHERE document_id = ? AND extractor = ?",
            (document_id, extractor),
        ).fetchone()
        return int(row[0])

    def document_metric_keys(self, document_id: int) -> set[str]:
        return {
            str(row[0])
            for row in self.conn.execute(
                "SELECT DISTINCT metric_key FROM facts WHERE document_id = ?", (document_id,)
            )
        }

    def has_reported_facts(self, document_id: int) -> bool:
        """Whether an admitted reported figure came from this document."""
        return (
            self.conn.execute(
                "SELECT 1 FROM facts WHERE document_id = ? AND kind = 'reported' "
                "AND +status = 'admitted' LIMIT 1",
                (document_id,),
            ).fetchone()
            is not None
        )

    def document_has_content(self, document_id: int, extractor: str | None = None) -> bool:
        """Any fact or passage of the document; with ``extractor``, a fact that one made."""
        if extractor is not None:
            return self.fact_count(document_id, extractor) > 0
        row = self.conn.execute(
            "SELECT EXISTS (SELECT 1 FROM facts WHERE document_id = ?) "
            "OR EXISTS (SELECT 1 FROM passages WHERE document_id = ?)",
            (document_id, document_id),
        ).fetchone()
        return bool(row[0])

    def document_lines(self, document_id: int) -> set[tuple[str, str]]:
        """(metric key, source tag) pairs a document already holds facts for."""
        return {
            (str(r[0]), str(r[1]))
            for r in self.conn.execute(
                "SELECT DISTINCT metric_key, raw_label FROM facts WHERE document_id = ?",
                (document_id,),
            )
        }

    def set_coverage(self, row: Mapping[str, Any]) -> None:
        """One acquisition and extraction status per issuer, period and document kind."""
        keys = tuple(row)
        self.conn.execute(
            f"INSERT OR REPLACE INTO coverage ({', '.join(keys)}) "  # nosec B608
            f"VALUES ({', '.join('?' for _ in keys)})",
            tuple(row[key] for key in keys),
        )

    def last_acquired(self, issuer_id: int, kind: str) -> str | None:
        """When one kind of document was last fetched, changed or not."""
        row = self.conn.execute(
            "SELECT MAX(checked_at) FROM coverage WHERE issuer_id = ? AND document_kind = ? "
            "AND acquisition_status = 'acquired'",
            (issuer_id, kind),
        ).fetchone()
        return str(row[0]) if row[0] else None

    def coverage(self, issuer_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM coverage WHERE issuer_id = ? ORDER BY period_end DESC, document_kind",
            (issuer_id,),
        ).fetchall()

    def release_facts(self, issuer_id: int, extractors: Sequence[str]) -> list[sqlite3.Row]:
        marks = ", ".join("?" for _ in extractors)
        return self.conn.execute(
            f"SELECT * FROM facts WHERE issuer_id = ? AND extractor IN ({marks}) "  # nosec B608
            "ORDER BY id",
            (issuer_id, *extractors),
        ).fetchall()

    def fiscal_year_end_month(self, issuer_id: int) -> int:
        """Month the fiscal year ends (``fiscal_year_end`` is SEC's ``MMDD``); December if unknown."""
        return self.stated_fiscal_year_end_month(issuer_id) or 12

    def stated_fiscal_year_end_month(self, issuer_id: int) -> int | None:
        """Month the fiscal year ends, or None when no source has stated it."""
        row = self.conn.execute(
            "SELECT fiscal_year_end FROM issuers WHERE id = ?", (issuer_id,)
        ).fetchone()
        text = str(row["fiscal_year_end"] or "") if row else ""
        if not (text[:2].isdigit() and 1 <= int(text[:2]) <= 12):
            return None
        # A 52/53-week year that ends in a month's first days (``1101``) closes the month before.
        early = text[2:4].isdigit() and int(text[2:4]) < 10
        return (int(text[:2]) - 2) % 12 + 1 if early else int(text[:2])

    def set_fiscal_year_end(self, issuer_id: int, mmdd: str) -> None:
        self.conn.execute("UPDATE issuers SET fiscal_year_end = ? WHERE id = ?", (mmdd, issuer_id))

    def set_issuer_accounting(
        self,
        issuer_id: int,
        *,
        accounting_standard: str | None = None,
        filing_regime: str | None = None,
    ) -> None:
        """Store inferred ``accounting_standard`` (US-GAAP/IFRS) and/or ``filing_regime``."""
        if accounting_standard is not None:
            self.conn.execute(
                "UPDATE issuers SET accounting_standard = ? WHERE id = ?",
                (accounting_standard, issuer_id),
            )
        if filing_regime is not None:
            self.conn.execute(
                "UPDATE issuers SET filing_regime = ? WHERE id = ?",
                (filing_regime, issuer_id),
            )

    def filing_regime(self, issuer_id: int) -> str | None:
        """The forms SEC's index lists for the issuer (``10-K/10-Q`` ...), or None."""
        row = self.conn.execute(
            "SELECT filing_regime FROM issuers WHERE id = ?", (issuer_id,)
        ).fetchone()
        return str(row["filing_regime"]) if row and row["filing_regime"] else None

    def set_cells(self, passage_id: int, cells_json: str) -> None:
        """A kept table's cells as a later reader reads them; its text and id stay as cited."""
        self.conn.execute(
            "UPDATE passages SET cells_json = ? WHERE id = ? AND kind = 'table'",
            (cells_json, passage_id),
        )

    def supersede_fact(self, fact_id: int, reason_code: str) -> None:
        """Mark an existing fact superseded (allowed by ``facts_values_immutable``)."""
        self.conn.execute(
            "UPDATE facts SET status = 'superseded', reason_code = ? WHERE id = ?",
            (reason_code, fact_id),
        )

    def metric_dims(self, issuer_id: int, metric_key: str) -> list[str]:
        """All ``dims_json`` strings stored for ``(issuer_id, metric_key)`` across statuses."""
        return [
            str(row[0] or "{}")
            for row in self.conn.execute(
                "SELECT dims_json FROM facts WHERE issuer_id = ? AND metric_key = ?",
                (issuer_id, metric_key),
            ).fetchall()
        ]

    def blob_hashes(self) -> list[str]:
        """Every sha256 a document says the kernel holds bytes for."""
        return [
            str(row[0])
            for row in self.conn.execute(
                "SELECT DISTINCT sha256 FROM documents WHERE sha256 IS NOT NULL "
                "AND bytes_status = 'copied' ORDER BY sha256"
            )
        ]

    def fact_by_legacy_ref(self, legacy_ref: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT id, unit, status, reason_code FROM facts WHERE legacy_ref = ?", (legacy_ref,)
        ).fetchone()

    def runs(self, job: str, *, since: str | None = None) -> list[sqlite3.Row]:
        """The runs of ``job``, oldest first; with ``since``, those started at or after it."""
        bound, args = ("", (job,)) if since is None else ("AND started_at >= ? ", (job, since))
        return self.conn.execute(
            "SELECT id, started_at, status, reason_code, detail_json FROM runs "  # nosec B608
            f"WHERE job = ? {bound}ORDER BY id",
            args,
        ).fetchall()

    def jobs(self, prefix: str) -> list[str]:
        """Each job name in ``runs`` that starts with ``prefix``."""
        return [
            str(row[0])
            for row in self.conn.execute(
                "SELECT DISTINCT job FROM runs WHERE substr(job, 1, ?) = ? ORDER BY job",
                (len(prefix), prefix),
            )
        ]

    def last_run(self, job: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT id, started_at, ended_at, status FROM runs WHERE job = ? ORDER BY id DESC LIMIT 1",
            (job,),
        ).fetchone()
        return dict(row) if row else None

    def log_run(self, job: str, detail: Mapping[str, Any], *, at: str) -> None:
        """Record one finished step or owner decision in ``runs``, in the caller's transaction or
        in its own."""
        own = not self.in_transaction
        if own:
            self.begin()
        self.insert_one(
            "runs",
            {
                "job": job,
                "started_at": at,
                "ended_at": at,
                "status": "ok",
                "reason_code": None,
                "detail_json": json.dumps(detail),
            },
        )
        if own:
            self.commit()

    def last_detail(self, job: str) -> sqlite3.Row | None:
        """The newest run of ``job`` with its detail."""
        return self.conn.execute(
            "SELECT id, started_at, detail_json FROM runs WHERE job = ? ORDER BY id DESC LIMIT 1",
            (job,),
        ).fetchone()

    def latest_thesis_check(
        self, issuer_id: int, line_key: str, period_end: str
    ) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM thesis_checks WHERE issuer_id = ? AND line_key = ? AND period_end = ? "
            "ORDER BY id DESC LIMIT 1",
            (issuer_id, line_key, period_end),
        ).fetchone()

    def last_thesis_check(self, issuer_id: int) -> str | None:
        """When the thesis was last judged: the newest stored verdict's time. A rule the data
        cannot judge is not a judgement."""
        row = self.conn.execute(
            "SELECT MAX(checked_at) AS at FROM thesis_checks WHERE issuer_id = ? "
            "AND status != 'cannot_judge'",
            (issuer_id,),
        ).fetchone()
        return str(row["at"]) if row and row["at"] else None

    def put_thesis_check(self, row: Mapping[str, Any]) -> None:
        """Store one verdict in its (issuer, quarter, rule) slot, in place of the one there."""
        keys = tuple(row)
        slot = ("issuer_id", "period_end", "line_key")
        changes = ", ".join(f"{key} = excluded.{key}" for key in keys if key not in slot)
        self.conn.execute(
            f"INSERT INTO thesis_checks ({', '.join(keys)}) "  # nosec B608
            f"VALUES ({', '.join('?' for _ in keys)}) "
            f"ON CONFLICT ({', '.join(slot)}) DO UPDATE SET {changes}",
            tuple(row[key] for key in keys),
        )

    def prune_thesis_checks(
        self, issuer_id: int, period_end: str, thesis_sha256: str, keep: Collection[str]
    ) -> int:
        """Delete the quarter's verdicts judged under another thesis version for a rule not in
        ``keep``: the owner retired that rule. Returns how many went."""
        marks = ", ".join("?" for _ in keep)
        return self.conn.execute(
            "DELETE FROM thesis_checks WHERE issuer_id = ? AND period_end = ? "
            f"AND thesis_sha256 IS NOT ? AND line_key NOT IN ({marks})",  # nosec B608
            (issuer_id, period_end, thesis_sha256, *keep),
        ).rowcount

    def thesis_checks(self, issuer_id: int, period_end: str) -> list[sqlite3.Row]:
        """The latest verdict per rule for one quarter. A case line counts only when a rule
        was judged: rows stored before ``thesis.rollup`` refused such a case stay unread."""
        rows = self.conn.execute(
            "SELECT * FROM thesis_checks WHERE id IN (SELECT MAX(id) FROM thesis_checks "
            "WHERE issuer_id = ? AND period_end = ? GROUP BY line_key) ORDER BY line_key",
            (issuer_id, period_end),
        ).fetchall()
        rules = [row for row in rows if not str(row["line_key"]).startswith("case")]
        unjudged = bool(rules) and all(row["status"] == "cannot_judge" for row in rules)
        return rules if unjudged else rows

    # ---------------------------------------------------------------- journal

    def journal(
        self, *, issuer_id: int | None = None, status: str | None = None, ids: Sequence[int] = ()
    ) -> list[sqlite3.Row]:
        """Journal rows with their ticker, newest first."""
        marks = ",".join("?" * len(ids))
        return self.conn.execute(
            "SELECT j.*, i.ticker FROM journal j LEFT JOIN issuers i ON i.id = j.issuer_id "
            "WHERE (? IS NULL OR j.issuer_id = ?) AND (? IS NULL OR j.status = ?) "
            + (f"AND j.id IN ({marks}) " if ids else "")
            + "ORDER BY j.created_at DESC, j.id DESC",
            (issuer_id, issuer_id, status, status, *ids),
        ).fetchall()

    def journal_by_legacy_ref(self, legacy_ref: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM journal WHERE legacy_ref = ?", (legacy_ref,)
        ).fetchone()

    def update_journal(self, journal_id: int, fields: Mapping[str, Any]) -> None:
        allowed = {"status", "kind", "issuer_id", "updated_at", "ref_id", "detail_json"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"journal fields cannot change: {sorted(unknown)}")
        assignments = ", ".join(f"{name} = ?" for name in fields)
        self.conn.execute(
            f"UPDATE journal SET {assignments} WHERE id = ?", (*fields.values(), journal_id)
        )

    # -------------------------------------------------------------- decisions

    def decisions(
        self,
        *,
        issuer_id: int | None = None,
        status: str | None = None,
        statuses: Sequence[str] = (),
        ids: Sequence[int] = (),
    ) -> list[sqlite3.Row]:
        """Decisions with their ticker, newest first."""
        clauses: list[str] = []
        params: list[Any] = []
        if issuer_id is not None:
            clauses.append("d.issuer_id = ?")
            params.append(issuer_id)
        if status is not None:
            clauses.append("d.status = ?")
            params.append(status)
        if statuses:
            marks = ",".join("?" * len(statuses))
            clauses.append(f"d.status IN ({marks})")
            params.extend(statuses)
        if ids:
            marks = ",".join("?" * len(ids))
            clauses.append(f"d.id IN ({marks})")
            params.extend(ids)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        return self.conn.execute(
            "SELECT d.*, i.ticker FROM decisions d LEFT JOIN issuers i ON i.id = d.issuer_id "
            + where
            + "ORDER BY d.decided_on DESC, d.id DESC",
            params,
        ).fetchall()

    def decision_by_fill_group(self, fill_group: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT d.*, i.ticker FROM decisions d LEFT JOIN issuers i ON i.id = d.issuer_id "
            "WHERE d.fill_group = ?",
            (fill_group,),
        ).fetchone()

    def update_decision(self, decision_id: int, fields: Mapping[str, Any]) -> None:
        allowed = {
            "notes",
            "target_weight_pct",
            "size_usd",
            "fill_group",
            "status",
            "clarity_score",
            "clarity_json",
            "graded_at",
            "review_outcome",
            "review_note",
            "reviewed_at",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"decision fields cannot change: {sorted(unknown)}")
        assignments = ", ".join(f"{name} = ?" for name in fields)
        self.conn.execute(
            f"UPDATE decisions SET {assignments} WHERE id = ?", (*fields.values(), decision_id)
        )

    def conversations(self, *, scope: str | None = None) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT c.*, (SELECT body FROM messages m WHERE m.conversation_id = c.id "
            "AND m.role = 'user' ORDER BY m.id LIMIT 1) AS question FROM conversations c "
            "WHERE (? IS NULL OR c.scope = ?) ORDER BY c.id DESC",
            (scope, scope),
        ).fetchall()

    def messages(self, conversation_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM messages WHERE conversation_id = ? ORDER BY id", (conversation_id,)
        ).fetchall()

    # --- roster ---

    def set_portfolio(self, tickers: Sequence[str]) -> tuple[list[str], list[str]]:
        """Make ``tickers`` the portfolio; return (added, removed). Caller owns the transaction.

        A held stock is promoted out of ``owner_lists`` (``evaluation`` / ``watchlist``) so live
        holdings never stay tagged on a pre-buy list.
        """
        before = set(self.portfolio_tickers())
        wanted = {kernel_ticker(t) for t in tickers}
        for ticker in sorted(wanted - before):
            self.ensure_issuer(ticker, list_type="portfolio")
        for ticker in sorted(wanted):
            issuer_id = self.issuer_id(ticker)
            if issuer_id is not None:
                self.conn.execute("DELETE FROM owner_lists WHERE issuer_id = ?", (issuer_id,))
        for ticker in sorted(before - wanted):
            self.conn.execute("UPDATE issuers SET list_type = NULL WHERE ticker = ?", (ticker,))
        return sorted(wanted - before), sorted(before - wanted)

    def mark_peer(self, ticker: str) -> int:
        """Follow ``ticker`` as a value-chain peer; a name with a list keeps it."""
        issuer_id = self.ensure_issuer(ticker)
        self.conn.execute(
            "UPDATE issuers SET list_type = 'peer' WHERE id = ? AND list_type IS NULL", (issuer_id,)
        )
        return issuer_id

    def is_peer(self, ticker: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM issuers WHERE ticker = ? AND list_type = 'peer'", (ticker,)
        ).fetchone()
        return row is not None

    def owner_list(self, name: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT o.*, i.ticker FROM owner_lists o JOIN issuers i ON i.id = o.issuer_id "
            "WHERE o.list = ? ORDER BY i.ticker",
            (name,),
        ).fetchall()

    def add_to_list(
        self,
        name: str,
        ticker: str,
        *,
        added_at: str,
        note: str | None = None,
        author: str = "owner",
        legacy_ref: str | None = None,
    ) -> bool:
        """True when added; False when the issuer is already on the list."""
        issuer_id = self.ensure_issuer(ticker)
        cursor = self.conn.execute(
            "INSERT OR IGNORE INTO owner_lists (issuer_id, list, added_at, note, author, legacy_ref) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (issuer_id, name, added_at, note, author, legacy_ref),
        )
        return cursor.rowcount == 1

    def remove_from_list(self, name: str, ticker: str) -> bool:
        cursor = self.conn.execute(
            "DELETE FROM owner_lists WHERE list = ? AND issuer_id = "
            "(SELECT id FROM issuers WHERE ticker = ?)",
            (name, kernel_ticker(ticker)),
        )
        return cursor.rowcount == 1

    # --- reader queries ---

    def issuer_metric_keys(self, issuer_id: int) -> list[str]:
        """Every metric with an admitted fact for this issuer."""
        return [
            str(row[0])
            for row in self.conn.execute(
                "SELECT DISTINCT metric_key FROM facts WHERE issuer_id = ? AND +status = 'admitted' "
                "ORDER BY metric_key",
                (issuer_id,),
            )
        ]

    def add_conversation(
        self, scope: str, messages: Sequence[Mapping[str, Any]], conversation_id: int | None = None
    ) -> int:
        """One Ask exchange in one transaction: a new conversation, or a follow-up turn
        appended to ``conversation_id``."""
        own = not self.in_transaction
        if own:
            self.begin()
        stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        if conversation_id is None:
            conversation_id = self.insert_one(
                "conversations", {"scope": scope, "started_at": stamp}
            )
        for message in messages:
            self.insert_one(
                "messages", {"conversation_id": conversation_id, "created_at": stamp, **message}
            )
        if own:
            self.commit()
        return conversation_id

    def thesis_periods(self, issuer_id: int) -> list[str]:
        """Quarters with a judged verdict, newest first. A quarter where every rule is
        ``cannot_judge`` (not reported yet, or no figure stored) is absent evidence: it must
        not replace the last judged quarter in the reader. Judged dates that name one fiscal
        quarter end are listed once: the date most facts use, else the one with most verdicts."""
        from kernel import facts  # builds on store

        ends = [
            str(row[0])
            for row in self.conn.execute(
                "SELECT DISTINCT period_end FROM thesis_checks WHERE issuer_id = ? "
                "AND period_end IS NOT NULL ORDER BY period_end DESC",
                (issuer_id,),
            )
        ]
        counts = {
            end: sum(row["status"] != "cannot_judge" for row in self.thesis_checks(issuer_id, end))
            for end in ends
        }
        stored = self.fiscal_ends(issuer_id)
        return [
            max(near, key=lambda end: (facts.canonical_end(stored, end) == end, counts[end], end))
            for near in reversed(facts.quarters(end for end in ends if counts[end]))
        ]

    def alert_exists(self, issuer_id: int, kind: str, key: str, *, open_only: bool = False) -> bool:
        """An alert of this kind whose body starts with ``key`` (its stable first sentence),
        dismissed or not; with ``open_only``, one still open."""
        return (
            self.conn.execute(
                "SELECT 1 FROM alerts WHERE issuer_id = ? AND kind = ? AND substr(body, 1, ?) = ? "
                "AND (? = 0 OR resolved_at IS NULL) LIMIT 1",
                (issuer_id, kind, len(key), key, int(open_only)),
            ).fetchone()
            is not None
        )

    def fact_for_label(self, issuer_id: int, raw_label: str, period_end: str) -> int | None:
        """The fact holding a source tag's value for one period, admitted rows first."""
        row = self.conn.execute(
            "SELECT id FROM facts WHERE issuer_id = ? AND raw_label = ? "
            "AND substr(period_end, 1, 10) = ? ORDER BY status = 'admitted' DESC, id DESC LIMIT 1",
            (issuer_id, raw_label, period_end[:10]),
        ).fetchone()
        return None if row is None else int(row["id"])

    def metric_labels(self, issuer_id: int, prefix: str) -> list[tuple[str, str]]:
        """(key, label) of the issuer's own metrics whose key starts with ``prefix``."""
        rows = self.conn.execute(
            "SELECT key, label FROM metrics WHERE issuer_id = ? AND substr(key, 1, ?) = ? "
            "ORDER BY key",
            (issuer_id, len(prefix), prefix),
        )
        return [(str(r["key"]), str(r["label"])) for r in rows]

    def alerts(
        self, *, issuer_id: int | None = None, open_only: bool = True, limit: int = 200
    ) -> list[sqlite3.Row]:
        """Alerts with their ticker, newest first; dismissed ones only when asked."""
        return self.conn.execute(
            "SELECT a.*, i.ticker FROM alerts a LEFT JOIN issuers i ON i.id = a.issuer_id "
            "WHERE (? IS NULL OR a.issuer_id = ?) AND (? = 0 OR a.resolved_at IS NULL) "
            "ORDER BY a.id DESC LIMIT ?",
            (issuer_id, issuer_id, int(open_only), limit),
        ).fetchall()

    def resolve_alert(self, alert_id: int, stamp: str) -> None:
        self.conn.execute("UPDATE alerts SET resolved_at = ? WHERE id = ?", (stamp, alert_id))

    def resolve_alerts(self, issuer_id: int, kind: str, key: str, stamp: str) -> None:
        """Close the open alerts of this kind whose body starts with ``key``."""
        self.conn.execute(
            "UPDATE alerts SET resolved_at = ? WHERE issuer_id = ? AND kind = ? "
            "AND substr(body, 1, ?) = ? AND resolved_at IS NULL",
            (stamp, issuer_id, kind, len(key), key),
        )

    def resolve_alerts_bulk(
        self,
        stamp: str,
        *,
        ticker: str | None = None,
        issuer_id: int | None = None,
        kind: str | None = None,
        older_than_days: int | None = None,
        alert_ids: Sequence[int] | None = None,
    ) -> int:
        """Close every open alert that meets all the filters given; return how many. No filter
        at all is refused. An ``ops:`` note says the loop has stopped on a quarter, so only its
        own kind or id closes it, never a sweep over a name or an age."""
        clauses: list[str] = ["resolved_at IS NULL"]
        params: list[Any] = [stamp]
        if ticker is not None:
            found = self.issuer_id(ticker)
            if found is None:
                raise ValueError(f"unknown issuer {ticker}")
            clauses.append("issuer_id = ?")
            params.append(found)
        if issuer_id is not None:
            clauses.append("issuer_id = ?")
            params.append(issuer_id)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        if older_than_days is not None:
            if not 1 <= older_than_days <= 36_500:
                raise ValueError("an alert age is 1 to 36,500 days")
            cutoff = dt.datetime.now(dt.UTC).date() - dt.timedelta(days=older_than_days)
            clauses.append("substr(created_at, 1, 10) < ?")
            params.append(cutoff.isoformat())
        if alert_ids is not None:
            clauses.append("id IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(list(alert_ids)))
        if len(clauses) == 1:
            raise ValueError("name a ticker, a kind, an age or the alerts to dismiss")
        if kind is None and alert_ids is None:
            clauses.append("substr(kind, 1, 4) <> 'ops:'")
        return self.conn.execute(
            f"UPDATE alerts SET resolved_at = ? WHERE {' AND '.join(clauses)}",  # nosec B608
            params,
        ).rowcount

    def artifact_list(self, issuer_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT id, kind, period_end, created_at, verification FROM artifacts "
            "WHERE issuer_id = ? ORDER BY period_end DESC, id DESC",
            (issuer_id,),
        ).fetchall()

    def artifact_by_id(self, artifact_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT a.*, i.ticker FROM artifacts a LEFT JOIN issuers i ON i.id = a.issuer_id "
            "WHERE a.id = ?",
            (artifact_id,),
        ).fetchone()

    def documents_missing_bytes(
        self, tickers: Sequence[str] | None = None, limit: int | None = None
    ) -> list[sqlite3.Row]:
        """Carried documents with a URL and a hash whose bytes were never kept."""
        names = [t.upper() for t in tickers or []]
        return self.conn.execute(
            "SELECT d.id, i.ticker, d.url, d.sha256 FROM documents AS d "
            "JOIN issuers AS i ON i.id = d.issuer_id "
            "WHERE d.bytes_status = 'not_attempted' AND d.url LIKE 'http%' "
            "AND d.sha256 IS NOT NULL "
            f"AND (? = 0 OR i.ticker IN ({', '.join('?' for _ in names) or 'NULL'})) "  # nosec B608
            "ORDER BY d.id LIMIT ?",
            (len(names), *names, -1 if limit is None else limit),
        ).fetchall()

    def mark_bytes_kept(self, document_id: int, size: int) -> None:
        """The only change to a carried document row: its bytes are now in the blob store."""
        self.conn.execute(
            "UPDATE documents SET bytes_status = 'copied', byte_size = ? WHERE id = ?",
            (size, document_id),
        )

    def blob_document(self, sha256: str) -> sqlite3.Row | None:
        """The first document whose stored bytes have this hash."""
        return self.conn.execute(
            "SELECT * FROM documents WHERE sha256 = ? ORDER BY id LIMIT 1", (sha256,)
        ).fetchone()

    # --- series: dated market and model observations (append-only) ------------------------

    def add_series(self, rows: Sequence[Mapping[str, Any]]) -> list[int]:
        """Insert observations and return their ids. A row equal in key, date, publisher and
        capture time to a stored one is the same observation: its id comes back unchanged."""
        own = not self.in_transaction
        if own:
            self.begin()
        ids: list[int] = []
        for row in rows:
            found = self.conn.execute(
                "SELECT id FROM series WHERE series_key = ? AND observed_on = ? AND publisher = ? "
                "AND captured_at = ?",
                (row["series_key"], row["observed_on"], row["publisher"], row["captured_at"]),
            ).fetchone()
            ids.append(int(found[0]) if found else self.insert_one("series", row))
        if own:
            self.commit()
        return ids

    def series_by_id(self, ids: Sequence[int]) -> list[sqlite3.Row]:
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        return self.conn.execute(
            f"SELECT * FROM series WHERE id IN ({marks}) ORDER BY id", tuple(ids)
        ).fetchall()

    def series(
        self,
        series_key: str,
        *,
        start: str | None = None,
        end: str | None = None,
        latest_only: bool = False,
    ) -> list[sqlite3.Row]:
        """Current (not superseded) observations of one key between two dates, oldest first;
        the newest capture wins when one date was observed twice."""
        rows = self.conn.execute(
            "SELECT * FROM series s WHERE series_key = ? AND observed_on >= ? AND observed_on <= ? "
            "AND NOT EXISTS (SELECT 1 FROM series n WHERE n.supersedes_id = s.id) "
            + (
                "ORDER BY observed_on DESC, captured_at DESC, id DESC LIMIT 1"
                if latest_only
                else "ORDER BY observed_on, captured_at, id"
            ),
            (series_key, start or "0000", end or "9999"),
        ).fetchall()
        by_date = {str(row["observed_on"]): row for row in rows}
        out = [by_date[day] for day in sorted(by_date)]
        return out[-1:] if latest_only else out

    def latest_series(self, ticker: str, kind: str, prefix: str) -> list[sqlite3.Row]:
        """The latest current observation of each of a ticker's series whose key starts with
        ``prefix``, in key order: ``series(key, latest_only=True)`` for all of them at once."""
        rows = self.conn.execute(
            "SELECT * FROM series s WHERE ticker = ? AND kind = ? "
            "AND series_key >= ? AND series_key < ? "
            "AND NOT EXISTS (SELECT 1 FROM series n WHERE n.supersedes_id = s.id) "
            "ORDER BY series_key, observed_on, captured_at, id",
            (ticker, kind, prefix, prefix + "\uffff"),
        ).fetchall()
        return list({str(row["series_key"]): row for row in rows}.values())

    def newest_observed(self, prefix: str) -> str | None:
        """The latest ``observed_on`` of any series whose key starts with ``prefix``."""
        row = self.conn.execute(
            "SELECT MAX(observed_on) FROM series WHERE series_key >= ? AND series_key < ?",
            (prefix, prefix + "\uffff"),
        ).fetchone()
        return None if row[0] is None else str(row[0])

    def series_keys(self, ticker: str, kind: str) -> list[str]:
        """A ticker's series keys, with those carried under its other share class: legacy kept
        GOOGL's DCF runs and factor loadings as GOOG, and rows are append-only."""
        names = ticker_aliases(ticker)
        marks = ", ".join("?" for _ in names)
        return [
            str(row[0])
            for row in self.conn.execute(
                f"SELECT DISTINCT series_key FROM series WHERE ticker IN ({marks}) "  # nosec B608
                "AND kind = ? ORDER BY 1",
                (*names, kind),
            )
        ]

    def series_tickers(self, kind: str) -> list[str]:
        """Every ticker with a series of this kind, a share-class alias as the kernel's."""
        return sorted(
            {
                kernel_ticker(str(row[0]))
                for row in self.conn.execute(
                    "SELECT DISTINCT ticker FROM series WHERE kind = ? AND ticker IS NOT NULL",
                    (kind,),
                )
            }
        )

    # --- settings: owner state by key (the shared DCF set keeps its versions here) ------------

    def settings(self, prefix: str) -> list[sqlite3.Row]:
        """Every setting whose key starts with ``prefix``, by key."""
        return self.conn.execute(
            "SELECT key, value_json FROM settings WHERE substr(key, 1, ?) = ? ORDER BY key",
            (len(prefix), prefix),
        ).fetchall()

    def put_setting(self, key: str, value_json: str, *, replace: bool = True) -> bool:
        """Write one setting; with ``replace`` False an existing key is kept. True when written."""
        verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
        cursor = self.conn.execute(
            f"{verb} INTO settings (key, value_json) VALUES (?, ?)", (key, value_json)
        )
        return cursor.rowcount == 1

    def close(self) -> None:
        self.conn.close()


# --- Schema v7 migration: journal -> typed decisions + governance purge -----------------------

_V7_CASH = frozenset({"FDRXX", "SGOV", "SPAXX", "VMFXX", "CASH"})
_V7_PASSIVE = frozenset(
    {"VOO", "VTI", "SPY", "RSP", "QNDX", "AVDE", "AVUV", "QQQ", "VUG", "VTV", "IWM", "MTUM"}
)
_V7_BARE_FILL_RE = re.compile(
    r"^(buy|sell|add|trim|initiate|hold|pass)\s+[a-z0-9._-]+(\s*\(\$?-?[0-9,]+(?:\.[0-9]+)?\))?$"
)


def _v7_json(raw: object) -> dict[str, Any]:
    if not raw or not isinstance(raw, str):
        return {}
    try:
        loaded: object = json.loads(raw)
    except ValueError:
        return {}
    return cast(dict[str, Any], loaded) if isinstance(loaded, dict) else {}


def _v7_boilerplate(body: str) -> bool:
    low = body.strip().lower()
    if not low:
        return True
    if low.startswith(
        ("auto-reconciled from tracker fills", "seed:decision:", "exec:", "tracker-detected ")
    ):
        return True
    return bool(_V7_BARE_FILL_RE.fullmatch(low))


def _v7_falsifier(val: object) -> str | None:
    if not val:
        return None
    text = str(val).strip()
    if not text or text.lower().startswith(("n/a", "diagnostic test")):
        return None
    return text


def _v7_size_usd(detail: Mapping[str, Any], body_obj: Mapping[str, Any], body: str) -> float | None:
    for cand in (
        detail.get("size_usd"),
        detail.get("amount_usd"),
        body_obj.get("approx_reinvested_usd"),
        body_obj.get("amount_usd"),
        body_obj.get("size_usd"),
    ):
        if cand is not None:
            try:
                val = abs(float(cand))
                if val > 0:
                    return round(val, 2)
            except (TypeError, ValueError):
                pass
    match = re.search(r"(?:about\s+)?\$([0-9,]+(?:\.[0-9]+)?)(k)?", body, re.IGNORECASE)
    if match:
        val = float(match.group(1).replace(",", ""))
        return round(val * 1000.0 if match.group(2) else val, 2)
    return None


def _v7_ticker(
    row: sqlite3.Row, detail: Mapping[str, Any], body_obj: Mapping[str, Any]
) -> str | None:
    for cand in (row["ticker"], detail.get("ticker"), body_obj.get("ticker")):
        if cand:
            return kernel_ticker(str(cand))
    body = str(row["body"] or "")
    m1 = re.search(
        r"Decision checkpoint:\s*(?:initiate|buy|add|trim|sell|hold|pass)\s+([A-Z]{1,5})\b", body
    )
    if m1:
        return kernel_ticker(m1.group(1))
    m2 = re.search(r"\bBought\b.*?\bof\s+([A-Z]{2,5})\b", body)
    return kernel_ticker(m2.group(1)) if m2 else None


def _v7_action(detail: Mapping[str, Any], body_obj: Mapping[str, Any], body: str) -> str:
    for cand in (
        detail.get("recommendation_kind"),
        detail.get("action"),
        body_obj.get("action"),
        body_obj.get("recommendation_kind"),
        body_obj.get("side"),
    ):
        if cand:
            act = str(cand).strip().lower()
            if act == "initiate":
                return "buy"
            if act in {"avoid", "watch"}:
                return "pass"
            if act in {"buy", "add", "trim", "sell", "hold", "pass", "size"}:
                return act
    m = re.match(
        r"^(?:Decision checkpoint:\s*)?(BUY|ADD|TRIM|SELL|INITIATE|HOLD|PASS)\b",
        body.strip(),
        re.IGNORECASE,
    )
    if m:
        act = m.group(1).lower()
        return "buy" if act == "initiate" else act
    if re.search(r"\bMoved\b.*?\bto\s+[A-Z]{2,5}\b", body):
        return "add"
    if re.search(r"\b(sold|exited)\b", body, re.IGNORECASE) and not re.search(
        r"\b(bought|reinvested)\b", body, re.IGNORECASE
    ):
        return "sell"
    if re.search(r"\b(bought|reinvested)\b", body, re.IGNORECASE):
        return "buy"
    if re.search(r"\btrim\b", body, re.IGNORECASE):
        return "trim"
    if re.search(r"\badd\b", body, re.IGNORECASE):
        return "add"
    return "buy"


def _v7_date(row: sqlite3.Row, detail: Mapping[str, Any], body_obj: Mapping[str, Any]) -> str:
    for cand in (
        detail.get("made_at"),
        detail.get("decision_date"),
        body_obj.get("decision_date"),
        body_obj.get("date"),
    ):
        if cand and re.match(r"^\d{4}-\d{2}-\d{2}", str(cand)):
            return str(cand)[:10]
    m = re.match(r"^(\d{4}-\d{2}-\d{2})\b", str(row["body"] or "").strip())
    return m.group(1) if m else str(row["created_at"])[:10]


def _v7_ensure_issuer(conn: sqlite3.Connection, ticker: str) -> int:
    sym = kernel_ticker(ticker)
    found = conn.execute("SELECT id FROM issuers WHERE ticker = ?", (sym,)).fetchone()
    if found is not None:
        return int(found[0])
    cur = conn.execute("INSERT INTO issuers (ticker) VALUES (?)", (sym,))
    assert cur.lastrowid is not None
    return int(cur.lastrowid)


def _v7_collate_notes(entries: Sequence[tuple[str, str]]) -> str | None:
    seen: list[tuple[str, str]] = []
    for day, raw in sorted(entries, key=lambda pair: (pair[0], pair[1])):
        text = raw.strip()
        if not text:
            continue
        if any(text == prev or text in prev for _, prev in seen):
            continue
        seen = [(d, p) for d, p in seen if p not in text]
        seen.append((day, text))
    if not seen:
        return None
    return "\n".join(
        text if re.match(r"^\[\d{4}-\d{2}-\d{2}\]\s", text) else f"[{day}] {text}"
        for day, text in seen
    )


def _migrate_v7(conn: sqlite3.Connection) -> None:
    """Migrate real historical decisions and open target-weight intents from ``journal`` into
    the typed ``decisions`` table, then purge irrelevant rows from ``journal``."""
    rows = conn.execute(
        "SELECT j.*, i.ticker FROM journal j LEFT JOIN issuers i ON i.id = j.issuer_id "
        "ORDER BY j.id ASC"
    ).fetchall()
    if not rows:
        return
    body_by_id: dict[int, str] = {int(r["id"]): str(r["body"] or "").strip() for r in rows}

    # 1. Collect genuine decision candidates and open target-weight intents.
    candidates: list[dict[str, Any]] = []
    open_targets: list[dict[str, Any]] = []
    for row in rows:
        kind, author, status = str(row["kind"]), str(row["author"]), str(row["status"])
        detail = _v7_json(row["detail_json"])
        if kind == "intent":
            if (
                status == "open"
                and detail.get("intent_kind") == "target_weight_pct"
                and detail.get("intent_value") is not None
                and row["ticker"]
            ):
                open_targets.append(
                    {
                        "ticker": kernel_ticker(str(row["ticker"])),
                        "value": float(detail["intent_value"]),
                        "decided_on": str(row["created_at"])[:10],
                        "created_at": str(row["created_at"]),
                        "why": str(row["body"] or "").strip(),
                    }
                )
            continue
        if kind != "decision":
            continue
        if author == "agent" and detail.get("source") == "tracker":
            continue
        if author == "machine" and detail.get("decided_by") == "advisor":
            continue
        if status in {"archived", "superseded"}:
            continue

        body = str(row["body"] or "").strip()
        body_obj = _v7_json(body) if body.startswith("{") else {}
        why: str | None = None
        if body_obj:
            parts = [
                str(body_obj[k]).strip()
                for k in ("current_rationale", "rationale", "why", "thesis", "reason", "notes")
                if isinstance(body_obj.get(k), str) and str(body_obj[k]).strip()
            ]
            if not parts and isinstance(body_obj.get("current_rationale_note_id"), int):
                linked = body_by_id.get(int(body_obj["current_rationale_note_id"]))
                if linked:
                    parts.append(linked)
            why = " ".join(parts) if parts else None
        elif not _v7_boilerplate(body):
            stripped = re.match(
                r"^(?:Decision checkpoint:\s*)?(?:buy|sell|add|trim|initiate|hold|pass)\s+"
                r"[A-Z0-9._-]+(?:\s*\([^)]+\))?\s*(?:—|:|-)\s*(.+)$",
                body,
                re.IGNORECASE | re.DOTALL,
            )
            why = stripped.group(1).strip() if stripped else body

        falsifier = _v7_falsifier(detail.get("falsifier"))
        ticker = _v7_ticker(row, detail, body_obj)
        size_usd = _v7_size_usd(detail, body_obj, body)
        if ticker in _V7_CASH:
            continue
        if ticker and is_option_symbol(ticker):
            continue
        if ticker in _V7_PASSIVE and not why and not falsifier:
            continue
        if not why and not falsifier and size_usd is not None and size_usd < 250.0:
            continue

        action = _v7_action(detail, body_obj, body)
        side = (
            "buy" if action in {"buy", "add"} else "sell" if action in {"sell", "trim"} else action
        )
        day = _v7_date(row, detail, body_obj)
        note_parts = [p for p in (why, f"Falsifier: {falsifier}" if falsifier else None) if p]
        note_text = "\n".join(note_parts) if note_parts else None
        candidates.append(
            {
                "id": int(row["id"]),
                "ticker": ticker,
                "action": action,
                "side": side,
                "decided_on": day,
                "created_at": str(row["created_at"]),
                "size_usd": size_usd,
                "note_entries": [(day, note_text)] if note_text else [],
                "is_checkpoint": "checkpoint" in detail,
            }
        )

    # 2. Collate stranded prose rows (multi-ticker notes, Jul-1 retro narratives, same-month
    #    trades, and paired prose/fill rows within 30 days).
    multi = [c for c in candidates if c["ticker"] is None]
    singles = [c for c in candidates if c["ticker"] is not None]
    for note in multi:
        for note_day, text in note["note_entries"]:
            for item in singles:
                if item["decided_on"][:7] == note["decided_on"][:7] and str(item["ticker"]) in text:
                    item["note_entries"].append((note_day, text))

    jul1 = [c for c in singles if str(c["created_at"])[:10] == "2026-07-01" and c["note_entries"]]
    rest = [
        c for c in singles if not (str(c["created_at"])[:10] == "2026-07-01" and c["note_entries"])
    ]
    used_jul1: set[int] = set()
    for note in jul1:
        matches = [
            c
            for c in rest
            if c["ticker"] == note["ticker"]
            and c["side"] == note["side"]
            and c["decided_on"] <= "2026-07-06"
        ]
        if matches:
            matches[0]["note_entries"].extend(note["note_entries"])
            used_jul1.add(int(note["id"]))

    ordered = sorted(
        [c for c in jul1 if int(c["id"]) not in used_jul1] + rest,
        key=lambda c: (str(c["ticker"]), str(c["decided_on"]), str(c["side"]), int(c["id"])),
    )
    merged: list[dict[str, Any]] = []
    for item in ordered:
        placed = False
        for prev in reversed(merged):
            if prev["ticker"] != item["ticker"] or prev["side"] != item["side"]:
                continue
            same_month = str(prev["decided_on"])[:7] == str(item["decided_on"])[:7]
            gap = abs(
                (
                    dt.date.fromisoformat(str(item["decided_on"]))
                    - dt.date.fromisoformat(str(prev["decided_on"]))
                ).days
            )
            paired_fill = gap <= 30 and bool(prev["note_entries"]) != bool(item["note_entries"])
            if same_month or paired_fill:
                prev_had_notes = bool(prev["note_entries"])
                item_had_notes = bool(item["note_entries"])
                prev["note_entries"].extend(item["note_entries"])
                if item["size_usd"]:
                    if (
                        prev["size_usd"]
                        and same_month
                        and not item["is_checkpoint"]
                        and not prev["is_checkpoint"]
                        and not prev_had_notes
                        and not item_had_notes
                    ):
                        prev["size_usd"] = round(
                            float(prev["size_usd"]) + float(item["size_usd"]), 2
                        )
                    elif not prev["size_usd"] or float(item["size_usd"]) > float(prev["size_usd"]):
                        prev["size_usd"] = item["size_usd"]
                if item["action"] in {"add", "trim"} and prev["action"] in {"buy", "sell"}:
                    prev["action"] = item["action"]
                placed = True
                break
        if not placed:
            merged.append(item | {"target_weight_pct": None})

    # 3. Emit open target-weight intents as explicit active `size` decisions preserving ladder prose.
    for intent in open_targets:
        text = intent["why"] or f"target weight {intent['value']:g}%"
        merged.append(
            {
                "ticker": intent["ticker"],
                "action": "size",
                "side": "size",
                "decided_on": intent["decided_on"],
                "created_at": intent["created_at"],
                "size_usd": None,
                "target_weight_pct": intent["value"],
                "note_entries": [(intent["decided_on"], text)],
            }
        )

    for item in sorted(merged, key=lambda c: (str(c["decided_on"]), str(c["ticker"]))):
        ticker = str(item["ticker"])
        issuer_id = _v7_ensure_issuer(conn, ticker)
        day = str(item["decided_on"])
        notes = _v7_collate_notes(item["note_entries"])
        status = "active" if (notes or item["action"] == "size") else "needs_why"
        clarity_score = 0.0 if status == "needs_why" else None
        conn.execute(
            "INSERT INTO decisions ("
            "issuer_id, decided_on, action, size_usd, target_weight_pct, notes, source, "
            "fill_group, status, supersedes_id, clarity_score, clarity_json, graded_at, "
            "review_outcome, review_note, created_at, reviewed_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                issuer_id,
                day,
                item["action"],
                item["size_usd"],
                item["target_weight_pct"],
                notes,
                "migrated",
                None,
                status,
                None,
                clarity_score,
                None,
                None,
                None,
                None,
                str(item["created_at"]),
                None,
            ),
        )

    # 5. Purge non-governance rows from journal.
    conn.execute(
        "DELETE FROM journal WHERE NOT ("
        "(kind IN ('tenet', 'constraint') AND status IN ('open', 'superseded')) "
        "OR (kind = 'question' AND author = 'agent' AND status = 'open' "
        "    AND json_extract(detail_json, '$.source') = 'red_team')"
        ")"
    )


# --- Schema v8 migration: one artifact per evidence hash, one verdict per thesis slot ---------


_V8_CHECK_COLUMNS = {
    "unit": "TEXT",
    "threshold": "REAL",
    "comparator": "TEXT",
    "soft": "INTEGER NOT NULL DEFAULT 0",
}


def _v8_judged(rows: Iterable[sqlite3.Row]) -> set[tuple[str, str]]:
    """The judged rules among ``rows``, each with its verdict: what a case line rolls up."""
    return {
        (str(row["line_key"]), str(row["status"]))
        for row in rows
        if row["status"] != "cannot_judge" and not str(row["line_key"]).startswith("case")
    }


def _v8_merge_siblings(conn: sqlite3.Connection) -> bool:
    """Put the verdicts stored at two dates of one fiscal quarter end (2026-09-27 and 2026-09-30)
    at one of them, one row per rule: the date most facts use, else the one with most verdicts,
    else the latest. A judged verdict stays before ``cannot_judge``, then the row at that date,
    then the newest. A case line stays only when the judged rules that stay are the ones it
    rolled up: no case is a gap, a wrong one is a false verdict. Returns whether rows changed."""
    from kernel import facts  # builds on store

    store = KernelStore(conn, Path())  # for its reads
    checks: dict[int, dict[str, list[sqlite3.Row]]] = {}
    for row in conn.execute("SELECT * FROM thesis_checks WHERE period_end IS NOT NULL"):
        dates = checks.setdefault(int(row["issuer_id"]), {})
        dates.setdefault(str(row["period_end"]), []).append(row)
    drop: list[tuple[int]] = []
    move: list[tuple[str, int]] = []
    for issuer_id, dates in checks.items():
        stored = store.fiscal_ends(issuer_id)
        judged = {end: _v8_judged(rows) for end, rows in dates.items()}
        for near in facts.quarters(dates):
            if len(near) == 1:
                continue
            kept = max(
                near,
                key=lambda end: (facts.canonical_end(stored, end) == end, len(judged[end]), end),
            )
            ranked = sorted(
                (row for end in near for row in dates[end]),
                key=lambda row: (
                    row["status"] != "cannot_judge",
                    row["period_end"] == kept,
                    row["id"],
                ),
            )
            rules = _v8_judged({str(row["line_key"]): row for row in ranked}.values())
            stays = {  # the last, best row of each line
                str(row["line_key"]): row
                for row in ranked
                if not str(row["line_key"]).startswith("case")
                or judged[str(row["period_end"])] == rules
            }
            ids = {int(row["id"]) for row in stays.values()}
            drop += [(int(row["id"]),) for row in ranked if row["id"] not in ids]
            move += [(kept, int(r["id"])) for r in stays.values() if r["period_end"] != kept]
    conn.executemany("DELETE FROM thesis_checks WHERE id = ?", drop)
    conn.executemany("UPDATE thesis_checks SET period_end = ? WHERE id = ?", move)
    return bool(drop or move)


def _migrate_v8(conn: sqlite3.Connection) -> None:
    """Drop repeated ``artifacts`` and ``thesis_checks`` rows (one per slot stays), give
    ``thesis_checks`` the rule's unit, threshold, comparator and softness, build the two unique
    indexes, and drop option contracts stored as issuers that nothing refers to. A row with no
    issuer or no quarter has no slot, so it is never a repeat. Safe to run twice."""
    kept_as = {
        int(row["id"]): int(row["keep"])
        for row in conn.execute(
            "SELECT a.id, k.keep FROM artifacts a JOIN (SELECT issuer_id, kind, period_end, "
            "input_sha256, MAX(id) AS keep FROM artifacts WHERE issuer_id IS NOT NULL "
            "AND period_end IS NOT NULL GROUP BY issuer_id, kind, period_end, input_sha256 "
            "HAVING COUNT(*) > 1) k ON k.issuer_id = a.issuer_id AND k.kind = a.kind "
            "AND k.period_end = a.period_end AND k.input_sha256 = a.input_sha256 "
            "WHERE a.id != k.keep"
        )
    }
    before: dict[int, int | None] = {
        int(row["id"]): row["supersedes_id"]
        for row in conn.execute("SELECT id, supersedes_id FROM artifacts")
    }
    for child, parent in before.items():
        if child in kept_as or parent not in kept_as:
            continue
        # Walk back past the dropped versions. The version that stays can be newer than
        # ``child``, so pointing at it instead would close a loop.
        seen: set[int] = set()
        while parent is not None and parent in kept_as and parent not in seen:
            seen.add(parent)
            parent = before.get(parent)
        if parent == child or parent in kept_as:
            parent = None
        conn.execute("UPDATE artifacts SET supersedes_id = ? WHERE id = ?", (parent, child))
    conn.executemany(
        "UPDATE thesis_checks SET artifact_id = ? WHERE artifact_id = ?",
        [(keep, old) for old, keep in kept_as.items()],
    )
    conn.executemany("DELETE FROM artifacts WHERE id = ?", [(old,) for old in kept_as])
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS artifacts_unique_input "
        "ON artifacts (issuer_id, kind, period_end, input_sha256)"
    )

    conn.execute(
        "DELETE FROM thesis_checks WHERE period_end IS NOT NULL AND id NOT IN "
        "(SELECT MAX(id) FROM thesis_checks WHERE period_end IS NOT NULL "
        "GROUP BY issuer_id, period_end, line_key)"
    )
    while _v8_merge_siblings(conn):
        pass  # the date that stays can itself be near the next one
    have = {str(row["name"]) for row in conn.execute("PRAGMA table_info(thesis_checks)")}
    for name, kind in _V8_CHECK_COLUMNS.items():
        if name not in have:
            conn.execute(f"ALTER TABLE thesis_checks ADD COLUMN {name} {kind}")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS thesis_checks_unique_slot "
        "ON thesis_checks (issuer_id, period_end, line_key)"
    )

    # Every table that refers to an issuer, read from the file itself: a coverage row or an
    # owner decision keeps the issuer too.
    tables = [
        str(row["name"])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    ]
    children = [
        (table, str(key["from"]))
        for table in tables
        for key in conn.execute(f'PRAGMA foreign_key_list("{table}")')
        if key["table"] == "issuers"
    ]
    for issuer in conn.execute("SELECT id, ticker FROM issuers").fetchall():
        if OCC_RE.match(str(issuer["ticker"])) is None:
            continue
        used = any(
            conn.execute(
                f'SELECT 1 FROM "{table}" WHERE "{column}" = ? LIMIT 1',  # nosec B608
                (issuer["id"],),
            ).fetchone()
            for table, column in children
        )
        if not used:
            conn.execute("DELETE FROM issuers WHERE id = ?", (issuer["id"],))


_V10_CC_RE = re.compile(r"\b(?:constant[- ]currency|fx[- ]neutral|cer|organic)\b", re.IGNORECASE)
_V10_CURRENCIES = frozenset(
    {"USD", "EUR", "GBP", "TWD", "DKK", "CHF", "JPY", "BRL", "CAD", "CNY", "HKD", "KRW", "SEK"}
)


def _v10_basis(raw: object) -> str:
    low = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if low in {"gaap", "ifrs", "non_gaap", "ex_sbc", "other_disclosed"}:
        return low
    if low in {"adjusted", "non_gaap_adjusted", "ex_sbc_da"}:
        return "non_gaap"
    return "unspecified"


def _migrate_v10(conn: sqlite3.Connection) -> None:
    """Backfill existing admitted ``claim:*`` facts into the dedicated ``guidance`` table."""
    existing = {
        int(row["fact_id"])
        for row in conn.execute("SELECT fact_id FROM guidance WHERE fact_id IS NOT NULL")
    }
    rows = conn.execute(
        "SELECT id, issuer_id, metric_key, period_end, dims_json, value, text_value, unit, "
        "currency, basis, raw_value_text, excerpt, speaker, document_id, passage_id, captured_at "
        "FROM facts WHERE status = 'admitted' AND metric_key LIKE 'claim:%' ORDER BY id"
    ).fetchall()
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    batch: list[tuple[Any, ...]] = []
    for row in rows:
        fid = int(row["id"])
        if fid in existing:
            continue
        try:
            loaded_dims: object = json.loads(row["dims_json"] or "{}")
            dims: dict[str, Any] = (
                cast(dict[str, Any], loaded_dims) if isinstance(loaded_dims, dict) else {}
            )
        except ValueError:
            dims = {}
        try:
            loaded_bounds: object = json.loads(row["text_value"] or "{}")
            bounds: dict[str, Any] = (
                cast(dict[str, Any], loaded_bounds) if isinstance(loaded_bounds, dict) else {}
            )
        except ValueError:
            bounds = {}
        low: Any = bounds.get("low", row["value"])
        if not isinstance(low, (int, float)) or isinstance(low, bool):
            continue
        high: Any = bounds.get("high")
        high_val: float | None = (
            float(high) if isinstance(high, (int, float)) and not isinstance(high, bool) else None
        )
        span = str(bounds.get("span") or dims.get("span") or "quarter")
        if span not in {"quarter", "half", "year", "multi_year"}:
            span = "quarter"
        comp = str(bounds.get("comparator") or ("range" if high_val is not None else "eq"))
        if comp not in {"eq", "gt", "ge", "lt", "le", "range"}:
            comp = "range" if high_val is not None else "eq"
        if comp == "range" and high_val is None:
            comp = "eq"
        made = str(dims.get("made") or row["period_end"] or "")[:10]
        target = str(row["period_end"] or "")[:10]
        if not made or not target:
            continue
        quote = str(row["raw_value_text"] or row["excerpt"] or "").strip()
        unit = str(row["unit"] or "")
        ccy = row["currency"] or (unit if unit in _V10_CURRENCIES else None)
        raw_basis: object = row["basis"] if row["basis"] is not None else dims.get("basis")
        basis = _v10_basis(raw_basis)
        fx = "constant_currency" if _V10_CC_RE.search(quote) else "reported"
        seg = str(dims.get("segment") or "").strip()
        metric = str(row["metric_key"]).removeprefix("claim:")
        batch.append(
            (
                int(row["issuer_id"]),
                metric,
                seg,
                made,
                row["captured_at"],
                target,
                span,
                comp,
                float(low),
                high_val,
                unit,
                ccy,
                basis,
                fx,
                row["document_id"],
                row["passage_id"],
                row["speaker"],
                quote,
                fid,
                "active",
                None,
                str(row["captured_at"] or stamp),
            )
        )
    if batch:
        conn.executemany(
            "INSERT INTO guidance ("
            "issuer_id, metric_key, segment_dim, made_period_end, made_at, target_period_end, "
            "target_span, comparator, low, high, unit, currency, accounting_basis, fx_basis, "
            "document_id, passage_id, speaker, quote, fact_id, status, supersedes_id, created_at"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            batch,
        )
