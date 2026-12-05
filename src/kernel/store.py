"""The only module that runs SQL against the kernel database."""

from __future__ import annotations

import contextlib
import datetime as dt
import sqlite3
from collections.abc import Generator, Iterable, Mapping, Sequence
from importlib import resources
from pathlib import Path
from typing import Any

from kernel.issuers import kernel_ticker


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
            for statement in _statements(MIGRATIONS[number]):
                conn.execute(statement)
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
        self.conn.execute("BEGIN")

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
                self.conn.rollback()
            self.conn.isolation_level = previous

    def rollback(self) -> None:
        self.conn.rollback()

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

    def metric_keys(self, issuer_id: int, name: str) -> list[str]:
        """Keys whose key equals ``name``, or whose label matches it for this issuer."""
        rows = self.conn.execute(
            "SELECT key FROM metrics WHERE key = ? OR (lower(label) = lower(?) "
            "AND (issuer_id = ? OR family = 'financial')) ORDER BY key",
            (name, name, issuer_id),
        )
        return [str(row["key"]) for row in rows]

    def admitted_facts(self, issuer_id: int, metric_keys: Sequence[str]) -> list[sqlite3.Row]:
        """Admitted facts for an issuer and metrics, with the document fields resolution ranks on."""
        if not metric_keys:
            return []
        marks = ", ".join("?" for _ in metric_keys)
        return self.conn.execute(
            _RESOLVE_SELECT  # nosec B608
            + f"WHERE fact.issuer_id = ? AND fact.metric_key IN ({marks}) "
            "AND fact.status = 'admitted' ORDER BY fact.id",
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
        self, match: str, *, issuer_id: int | None = None, limit: int = 20
    ) -> list[sqlite3.Row]:
        """FTS5 search. ``match`` must already be a safe FTS5 expression."""
        return self.conn.execute(
            "SELECT passage.*, doc.issuer_id, doc.kind AS doc_kind, doc.period_end AS doc_period_end "
            "FROM passages_fts JOIN passages AS passage ON passage.id = passages_fts.rowid "
            "JOIN documents AS doc ON doc.id = passage.document_id "
            f"WHERE passages_fts MATCH ? AND (? IS NULL OR doc.issuer_id = ?) AND {CURRENT} "
            "ORDER BY passages_fts.rank LIMIT ?",
            (match, issuer_id, issuer_id, limit),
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

    def quarter_ends(self, issuer_id: int) -> list[tuple[str, int]]:
        """(period end, admitted fact count) of an issuer's single-quarter facts, newest first."""
        return [
            (str(row[0]), int(row[1]))
            for row in self.conn.execute(
                "SELECT substr(period_end, 1, 10) AS day, COUNT(*) FROM facts "
                "WHERE issuer_id = ? AND status = 'admitted' AND period_type LIKE 'Q%' "
                "AND period_end IS NOT NULL GROUP BY day ORDER BY day DESC",
                (issuer_id,),
            )
        ]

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
        """The issuer's id, created when new; a share-class alias lands on the kernel's ticker."""
        ticker = kernel_ticker(ticker)
        self.conn.execute("INSERT OR IGNORE INTO issuers (ticker) VALUES (?)", (ticker,))
        if list_type is not None:
            self.conn.execute(
                "UPDATE issuers SET list_type = ? WHERE ticker = ?", (list_type, ticker)
            )
        issuer_id = self.issuer_id(ticker)
        assert issuer_id is not None
        return issuer_id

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
        return self.conn.execute(
            "SELECT * FROM documents WHERE issuer_id = ? AND substr(period_end, 1, 10) = ? "
            "ORDER BY id",
            (issuer_id, period_end),
        ).fetchall()

    def artifacts_for(self, issuer_id: int, kind: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT id, period_end, created_at, input_sha256, supersedes_id FROM artifacts "
            "WHERE issuer_id = ? AND kind = ? ORDER BY id",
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

    def refused(self, job: str, input_sha256: str, gate: str) -> bool:
        """True when this gate version already refused ``job`` over exactly this input."""
        found = self.conn.execute(
            "SELECT 1 FROM runs WHERE job = ? AND status = 'refused' "
            "AND json_extract(detail_json, '$.input_sha256') = ? "
            "AND json_extract(detail_json, '$.gate') = ? LIMIT 1",
            (job, input_sha256, gate),
        ).fetchone()
        return found is not None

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

    def runs(self, job: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT id, started_at, status, detail_json FROM runs WHERE job = ? ORDER BY id",
            (job,),
        ).fetchall()

    def last_run(self, job: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT id, started_at, ended_at, status FROM runs WHERE job = ? ORDER BY id DESC LIMIT 1",
            (job,),
        ).fetchone()
        return dict(row) if row else None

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
        """When the thesis was last judged: the newest stored verdict's time."""
        row = self.conn.execute(
            "SELECT MAX(checked_at) AS at FROM thesis_checks WHERE issuer_id = ?", (issuer_id,)
        ).fetchone()
        return str(row["at"]) if row and row["at"] else None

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
        """Make ``tickers`` the portfolio; return (added, removed). Caller owns the transaction."""
        before = set(self.portfolio_tickers())
        wanted = {t.upper() for t in tickers}
        for ticker in sorted(wanted - before):
            self.ensure_issuer(ticker, list_type="portfolio")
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
            (name, ticker.upper()),
        )
        return cursor.rowcount == 1

    # --- reader queries ---

    def issuer_metric_keys(self, issuer_id: int) -> list[str]:
        """Every metric with an admitted fact for this issuer."""
        return [
            str(row[0])
            for row in self.conn.execute(
                "SELECT DISTINCT metric_key FROM facts WHERE issuer_id = ? AND status = 'admitted' "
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
        not replace the last judged quarter in the reader."""
        ends = [
            str(row[0])
            for row in self.conn.execute(
                "SELECT DISTINCT period_end FROM thesis_checks WHERE issuer_id = ? "
                "AND period_end IS NOT NULL ORDER BY period_end DESC",
                (issuer_id,),
            )
        ]
        return [
            end
            for end in ends
            if any(row["status"] != "cannot_judge" for row in self.thesis_checks(issuer_id, end))
        ]

    def alert_exists(self, issuer_id: int, kind: str, key: str) -> bool:
        """An alert of this kind whose body starts with ``key`` (its stable first sentence)."""
        return (
            self.conn.execute(
                "SELECT 1 FROM alerts WHERE issuer_id = ? AND kind = ? AND substr(body, 1, ?) = ? "
                "LIMIT 1",
                (issuer_id, kind, len(key), key),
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

    def newest_observed(self, prefix: str) -> str | None:
        """The latest ``observed_on`` of any series whose key starts with ``prefix``."""
        row = self.conn.execute(
            "SELECT MAX(observed_on) FROM series WHERE series_key >= ? AND series_key < ?",
            (prefix, prefix + "\uffff"),
        ).fetchone()
        return None if row[0] is None else str(row[0])

    def series_keys(self, ticker: str, kind: str) -> list[str]:
        return [
            str(row[0])
            for row in self.conn.execute(
                "SELECT DISTINCT series_key FROM series WHERE ticker = ? AND kind = ? ORDER BY 1",
                (ticker, kind),
            )
        ]

    def series_tickers(self, kind: str) -> list[str]:
        """Every ticker with a series of this kind."""
        return [
            str(row[0])
            for row in self.conn.execute(
                "SELECT DISTINCT ticker FROM series WHERE kind = ? AND ticker IS NOT NULL "
                "ORDER BY 1",
                (kind,),
            )
        ]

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
