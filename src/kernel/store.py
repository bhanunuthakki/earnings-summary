"""The only module that runs SQL against the kernel database."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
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

    def close(self) -> None:
        self.conn.close()
