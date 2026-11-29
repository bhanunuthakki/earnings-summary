"""The only module that runs SQL against the kernel database."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from importlib import resources
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1


def _schema_sql() -> str:
    return resources.files("kernel").joinpath("schema.sql").read_text(encoding="utf-8")


class KernelStore:
    """A single-writer handle on one kernel database file."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._columns: dict[str, tuple[str, ...]] = {}

    @classmethod
    def create(cls, path: Path) -> KernelStore:
        """Create a new kernel database. Refuse to touch an existing file."""
        if path.exists():
            raise FileExistsError(f"kernel database already exists: {path}")
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path.resolve().as_uri(), uri=True)
        conn.row_factory = sqlite3.Row
        conn.executescript(_schema_sql())
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.commit()
        return cls(conn)

    @classmethod
    def open(cls, path: Path) -> KernelStore:
        if not path.exists():
            raise FileNotFoundError(f"kernel database not found: {path}")
        conn = sqlite3.connect(path.resolve().as_uri(), uri=True)
        conn.row_factory = sqlite3.Row
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version != SCHEMA_VERSION:
            conn.close()
            raise RuntimeError(f"kernel schema version {version}, expected {SCHEMA_VERSION}")
        conn.execute("PRAGMA foreign_keys = ON")
        return cls(conn)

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

    def rollback(self) -> None:
        self.conn.rollback()

    def table_counts(self) -> dict[str, int]:
        tables = [
            str(row[0])
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'passages_fts%' ORDER BY name"
            )
        ]
        return {
            table: int(self.conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
            for table in tables
        }

    def facts_by_status(self) -> dict[str, int]:
        return {
            str(status): int(count)
            for status, count in self.conn.execute(
                "SELECT status, COUNT(*) FROM facts GROUP BY status ORDER BY status"
            )
        }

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
        row = self.conn.execute(
            "SELECT id FROM issuers WHERE ticker = ?", (ticker.upper(),)
        ).fetchone()
        return int(row["id"]) if row else None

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
            "SELECT fact.*, metric.label AS metric_label, doc.source AS doc_source, "  # nosec B608
            "doc.kind AS doc_kind, doc.filed_at AS doc_filed_at, doc.fetched_at AS doc_fetched_at "
            "FROM facts AS fact JOIN metrics AS metric ON metric.key = fact.metric_key "
            "LEFT JOIN documents AS doc ON doc.id = fact.document_id "
            f"WHERE fact.issuer_id = ? AND fact.metric_key IN ({marks}) "
            "AND fact.status = 'admitted' ORDER BY fact.id",
            (issuer_id, *metric_keys),
        ).fetchall()

    def facts_with_reason(self, reason_code: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT fact.*, metric.label AS metric_label, issuer.ticker AS ticker "
            "FROM facts AS fact JOIN metrics AS metric ON metric.key = fact.metric_key "
            "JOIN issuers AS issuer ON issuer.id = fact.issuer_id "
            "WHERE fact.reason_code = ? AND fact.status = 'candidate' ORDER BY fact.id",
            (reason_code,),
        ).fetchall()

    def mark_superseded(self, fact_ids: Sequence[int]) -> int:
        """Set the status of replaced facts. Values stay untouched (the trigger enforces it)."""
        count = 0
        for start in range(0, len(fact_ids), 500):
            chunk = list(fact_ids[start : start + 500])
            marks = ", ".join("?" for _ in chunk)
            cursor = self.conn.execute(
                f"UPDATE facts SET status = 'superseded' WHERE id IN ({marks})",  # nosec B608
                chunk,
            )
            count += cursor.rowcount
        return count

    def index_passages(self, document_id: int | None = None) -> int:
        """Add passages to the search index: all of them, or one document's."""
        self.conn.execute(
            "INSERT INTO passages_fts (rowid, text) SELECT id, text FROM passages "
            "WHERE ? IS NULL OR document_id = ?",
            (document_id, document_id),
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
            "WHERE passages_fts MATCH ? AND (? IS NULL OR doc.issuer_id = ?) "
            "ORDER BY passages_fts.rank LIMIT ?",
            (match, issuer_id, issuer_id, limit),
        ).fetchall()

    def passages(
        self, *, ids: Sequence[int] = (), document_id: int | None = None
    ) -> list[sqlite3.Row]:
        if document_id is not None:
            return self.conn.execute(
                "SELECT * FROM passages WHERE document_id = ? ORDER BY id", (document_id,)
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
        self.conn.execute("INSERT OR IGNORE INTO issuers (ticker) VALUES (?)", (ticker.upper(),))
        if list_type is not None:
            self.conn.execute(
                "UPDATE issuers SET list_type = ? WHERE ticker = ?", (list_type, ticker.upper())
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

    def finish_run(self, run_id: int, *, status: str, ended_at: str, detail_json: str) -> None:
        self.conn.execute(
            "UPDATE runs SET status = ?, ended_at = ?, detail_json = ? WHERE id = ?",
            (status, ended_at, detail_json, run_id),
        )

    def refused_readout(self, input_sha256: str, gate: str) -> bool:
        """True when this gate version already refused a readout over exactly this input."""
        found = self.conn.execute(
            "SELECT 1 FROM runs WHERE job = 'readout' AND status = 'refused' "
            "AND json_extract(detail_json, '$.input_sha256') = ? "
            "AND json_extract(detail_json, '$.gate') = ? LIMIT 1",
            (input_sha256, gate),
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

    def document_has_content(self, document_id: int) -> bool:
        row = self.conn.execute(
            "SELECT EXISTS (SELECT 1 FROM facts WHERE document_id = ?) "
            "OR EXISTS (SELECT 1 FROM passages WHERE document_id = ?)",
            (document_id, document_id),
        ).fetchone()
        return bool(row[0])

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

    def close(self) -> None:
        self.conn.close()
