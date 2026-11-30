"""The one-time cutover copies (``kernel.legacy``) on a synthetic legacy database: each keeps
its provenance, never runs legacy code, and copies nothing twice."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from kernel import factors, legacy, thesis
from kernel.store import KernelStore
from kernel.tests import legacy_schema

ROWS = """
INSERT INTO documents (id, ticker, source_type, doc_type, period_end, file_path, sha256,
    fetched_at, fetch_status, raw_bytes_size, source_url, accession_number, filing_date)
    VALUES (7, 'ACME', 'sec_edgar', '10-Q', '2026-06-30', 'docs/q2.htm', 'abc', '2026-08-01',
    'ok', 10, 'https://www.sec.gov/q2.htm', '0001-26-1', '2026-08-01');
INSERT INTO kpi_definitions VALUES (1, 'ACME', 'Net revenue retention', '%', NULL, 'quarterly'),
    (2, 'ACME', 'Net Revenue Retention', '%', 'a second definition', 'quarterly'),
    (3, 'ACME', 'Store count', 'count', NULL, 'quarterly'),
    (5, 'ACME', 'Total customers (millions)', 'count', NULL, 'quarterly'),
    (4, 'ZETA', 'Net revenue retention', '%', NULL, 'quarterly');
INSERT INTO kpi_facts (id, ticker, period_end, fiscal_period_type, kpi_definition_id, value,
    unit, source_doc_id, source_excerpt, confidence, extracted_by, supersedes_id, locator,
    currency) VALUES
    (10, 'ACME', '2026-03-31', 'Q1', 1, '118', '%', 7, 'NRR was 118%', 0.9, 'llm', NULL,
     '{"page": 3}', NULL),
    (11, 'ACME', '2026-06-30', 'Q2', 1, '120', '%', 7, 'NRR was 120%', 0.9, 'llm', NULL,
     '{"page": 4}', NULL),
    (12, 'ACME', '2026-06-30', 'Q2', 1, '121', '%', 7, 'NRR was 121%', 0.9, 'llm', 11, NULL, NULL),
    (13, 'ACME', '2026-06-30', 'Q2', 2, 'about 120', '%', NULL, NULL, NULL, 'manual', NULL, NULL, NULL),
    (14, 'ACME', '2026-06-30', 'Q2', 3, '40', 'count', NULL, NULL, NULL, 'llm', NULL, NULL, NULL),
    (15, 'ACME', '2026-06-30', 'Q2', 5, '142.6', 'count', NULL, NULL, NULL, 'llm', NULL, NULL,
     NULL);
INSERT INTO kpi_fact_semantic_contexts (id, kpi_fact_id, supersedes_context_id, status,
    reason_code, created_at) VALUES (5, 15, NULL, 'admitted', NULL, '2026-08-01');
INSERT INTO kpi_fact_semantic_contexts (id, kpi_fact_id, supersedes_context_id, status,
    reason_code, created_at, metric_name_as_reported, accounting_basis) VALUES
    (1, 10, NULL, 'admitted', NULL, '2026-05-01', 'Net revenue retention', 'non_gaap'),
    (2, 11, NULL, 'admitted', NULL, '2026-08-01', 'NRR', NULL),
    (3, 12, NULL, 'review', 'needs_review', '2026-08-02', NULL, NULL),
    (4, 12, 3, 'admitted', NULL, '2026-08-03', NULL, NULL);
INSERT INTO fact_observation_revisions VALUES ('kpi_facts', 10, 1, 'o1');
INSERT INTO reported_observations VALUES ('o1', 'kpi-v3');
INSERT INTO ask_sessions VALUES (1, 'portfolio', '2026-09-01');
INSERT INTO ask_turns VALUES (1, 1, 'user', 'What changed?', NULL, NULL, '2026-09-01'),
    (2, 1, 'assistant', 'Little.', '[{"doc": 7}]', 'm', '2026-09-01');
INSERT INTO analyst_notes VALUES (1, 'comment', 'ACME/2026-08-01/c1');
INSERT INTO business_factor_exposures VALUES
    (1, 'ACME', 'digital ad spend', 0.6, 'old', 'segment_derived', 's', 0, 0, '2026-01-01'),
    (2, 'ACME', 'digital ad spend', 0.7, 'ads', 'segment_derived', 's', 0, 1, '2026-02-01'),
    (3, 'ACME', 'rates/duration', 0.3, 'owner', 'segment_derived', 's', 1, 1, '2026-02-02');
INSERT INTO etf_holdings VALUES ('VWO', '2026-04-30', 'ACME', 'Acme', 0.01, 10, 100, 'Tech',
    'equity', 1, 'issuer:vanguard', '2026-05-02', 'BR');
"""


@pytest.fixture
def legacy_db(tmp_path: Path) -> Path:
    path = tmp_path / "legacy.db"
    conn = legacy_schema.create(path)
    conn.executescript(ROWS)
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    yield kernel
    kernel.close()


def _thesis(root: Path) -> None:
    root.mkdir(exist_ok=True)
    document = {
        "break_rules": [
            {
                "rule_id": "nrr",
                "kpi_name": "Net revenue retention",
                "comparator": "<",
                "threshold": 110,
                "unit": "%",
            }
        ],
        "tier_1_kpis": [{"name": "Gross margin"}],
        "break_rules_soft": ["Prose rule without a KPI."],
    }
    (root / "ACME.json").write_text(json.dumps(document))


def test_kpi_history_keeps_provenance_admission_and_supersession(
    store: KernelStore, legacy_db: Path, tmp_path: Path
) -> None:
    root = tmp_path / "holdings"
    _thesis(root)
    assert legacy.kpi_names("ACME", root) == {"net revenue retention", "gross margin"}
    done = legacy.copy_kpis(store, legacy_db, ["ACME"], root)
    assert done == {
        "ACME": {"metrics": 2, "facts": 4, "admitted": 2, "owner_admitted": 0, "unit_fixed": 0}
    }  # Store count is not a thesis KPI
    rows = {
        str(r["legacy_ref"]): r
        for r in store.conn.execute("SELECT * FROM facts WHERE legacy_ref IS NOT NULL")
    }
    first = rows["kpi_facts:10"]
    assert (first["value"], first["status"], first["basis"], first["extractor_version"]) == (
        118.0,
        "admitted",
        "non_gaap",
        "kpi-v3",
    )
    assert first["metric_key"] == "kpi:ACME:net_revenue_retention"
    (doc,) = store.documents_by_id([int(first["document_id"])])
    assert (doc["legacy_ref"], doc["kind"], doc["accession"]) == (
        "documents:7",
        "legacy:10-Q",
        "0001-26-1",
    )
    assert (rows["kpi_facts:11"]["status"], rows["kpi_facts:11"]["reason_code"]) == (
        "superseded",
        "legacy_superseded",
    )
    assert rows["kpi_facts:12"]["supersedes_id"] == rows["kpi_facts:11"]["id"]
    assert rows["kpi_facts:12"]["status"] == "admitted"  # its current context, not the first
    second = rows["kpi_facts:13"]
    assert (second["value"], second["text_value"], second["metric_key"]) == (
        None,
        "about 120",
        "kpi:ACME:net_revenue_retention_2",
    )
    assert legacy.copy_kpis(store, legacy_db, ["ACME"], root)["ACME"]["facts"] == 0
    assert store.restatements() == []  # carried history is not a new restatement
    issuer_id = store.issuer_id("ACME")
    assert issuer_id is not None  # one metric carries the rule's KPI name, so the rule is judgeable
    assert store.metric_keys(issuer_id, "Net revenue retention") == [
        "kpi:ACME:net_revenue_retention"
    ]


def test_a_count_its_name_states_in_millions_is_carried_in_millions(
    store: KernelStore, legacy_db: Path, tmp_path: Path
) -> None:
    """Legacy kept "Total customers (millions)" as 142.6 with unit count: a soft rule's
    5 (millions) threshold then read 1.4e-04. The figure is carried in millions, and a fact
    an earlier carry kept as a count gets a superseding row, never an edit."""
    root = tmp_path / "holdings"
    root.mkdir()
    document = {"tier_1_kpis": [{"name": "Total customers (millions)"}]}
    (root / "ACME.json").write_text(json.dumps(document))
    assert legacy.stated_unit("Total customers (millions)", "count") == "millions"
    assert legacy.stated_unit("Shares (in thousands of shares)", "count") == "thousands"
    assert legacy.stated_unit("Deals exceeding $5 million", "count") == "count"
    store.begin()
    issuer_id = store.ensure_issuer("ACME")
    store.insert_rows(
        "metrics",
        [{"key": "kpi:ACME:old", "issuer_id": issuer_id, "family": "kpi", "label": "old"}],
    )
    first = store.insert_one(
        "facts",
        {"issuer_id": issuer_id, "metric_key": "kpi:ACME:old", "period_end": "2026-06-30",
         "period_type": "Q2", "dims_json": "{}", "value": 142.6, "unit": "count",
         "kind": "reported", "status": "admitted", "legacy_ref": "kpi_facts:15"},
    )  # fmt: skip
    store.commit()
    assert legacy.copy_kpis(store, legacy_db, ["ACME"], root)["ACME"]["unit_fixed"] == 1
    (fixed,) = store.conn.execute("SELECT * FROM facts WHERE legacy_ref = 'kpi_facts:15#unit'")
    assert (fixed["value"], fixed["unit"], fixed["supersedes_id"]) == (142.6, "millions", first)
    assert fixed["status"] == "admitted"
    again = legacy.copy_kpis(store, legacy_db, ["ACME"], root)["ACME"]
    assert (again["facts"], again["unit_fixed"]) == (0, 0)
    assert thesis.convert(142.6 - 139.0, fixed["unit"], "millions") == pytest.approx(3.6)


def test_an_owner_admission_admits_carried_candidates_on_record(
    store: KernelStore, legacy_db: Path, tmp_path: Path
) -> None:
    root = tmp_path / "holdings"
    _thesis(root)
    decision = {"decided_by": "owner", "decided_at": "2026-11-29", "rationale": "Owner said so."}
    done = legacy.copy_kpis(store, legacy_db, ["ACME"], root, {"ACME": decision})
    assert done["ACME"] == {
        "metrics": 2,
        "facts": 4,
        "admitted": 2,
        "owner_admitted": 1,
        "unit_fixed": 0,
    }
    (fact,) = store.conn.execute("SELECT * FROM facts WHERE legacy_ref = 'kpi_facts:13'")
    assert (fact["status"], fact["reason_code"]) == ("admitted", "owner_decision:2026-11-29")
    (row,) = store.conn.execute("SELECT * FROM fact_decisions")
    assert (row["action"], row["decided_by"], row["decided_at"]) == ("admit", "owner", "2026-11-29")
    assert json.loads(row["payload_json"]) == {
        "fact_id": fact["id"],
        "was": "candidate",
        "legacy_reason": "legacy_semantic_none",
    }
    superseded = store.conn.execute("SELECT status FROM facts WHERE legacy_ref = 'kpi_facts:11'")
    assert superseded.fetchone()[0] == "superseded"  # only candidates are admitted
    assert set(legacy.OWNER_ADMITTED) == {"GOOGL"}  # the owner's 2026-11-29 decision


def test_ask_comments_and_series_copy_once(
    store: KernelStore, legacy_db: Path, tmp_path: Path
) -> None:
    assert legacy.copy_ask(store, legacy_db) == {"conversations": 1, "messages": 2}
    assert legacy.copy_ask(store, legacy_db) == {"conversations": 0, "messages": 0}
    (conversation,) = store.conversations(scope="PORTFOLIO")
    roles = [m["role"] for m in store.messages(int(conversation["id"]))]
    assert roles == ["user", "legacy_assistant"]

    comments = tmp_path / "report_comments" / "ACME"
    comments.mkdir(parents=True)
    (comments / "2026-08-01.json").write_text(
        json.dumps(
            {
                "ticker": "ACME",
                "report_date": "2026-08-01",
                "comments": [
                    {"id": "c1", "comment": "already in analyst_notes", "status": "open"},
                    {
                        "id": "c2",
                        "comment": "Why did margin fall?",
                        "intent": "ask_question",
                        "status": "addressed",
                        "created_at": "2026-08-02",
                    },
                ],
            }
        )
    )
    copied = legacy.copy_comments(store, comments.parent, legacy_db)
    assert copied == {
        "files": 2,
        "notes": 1,
        "copied": 1,
        "already_mirrored": 1,
        "anchored": 0,
    }
    assert legacy.copy_comments(store, comments.parent, legacy_db)["copied"] == 0
    row = store.journal_by_legacy_ref("report_comments:ACME/2026-08-01/c2")
    assert row is not None and (row["kind"], row["status"]) == ("question", "resolved")

    assert legacy.copy_series(store, legacy_db) == {"rows": 3, "series_ids": 3}
    assert legacy.copy_series(store, legacy_db) == {"rows": 3, "series_ids": 3}  # same ids back
    held = factors.current(store, "ACME")
    assert {f: (r["value"], r["publisher"]) for f, r in held.items()} == {
        "digital ad spend": (0.7, "legacy:segment_derived"),
        "rates/duration": (0.3, "owner"),
    }


def test_only_elevated_legacy_disclosure_changes_of_held_names_become_alerts(
    store: KernelStore, legacy_db: Path
) -> None:
    conn = legacy_schema.create(legacy_db.with_name("sweep.db"))
    conn.executemany(
        "INSERT INTO disclosure_events VALUES (?, ?, ?, 2025, 'FY', 's', ?, 'Old text.', ?, ?, "
        "'Restricts the margin rule.', '2026-07-25 21:15:39')",
        [
            (1, "ACME", "item_removed", "Item 1C removed", "new", "restricts_measurement"),
            (2, "ACME", "item_reworded", "Item 7 reworded", "new", "not_material"),
            (3, "ACME", "item_added", "Item 9 added", "dismissed", "restricts_measurement"),
            (4, "ZZZ", "item_removed", "Item 2 removed", "new", "restricts_measurement"),
        ],
    )
    conn.commit()
    conn.close()
    store.begin()
    store.ensure_issuer("ACME", list_type="portfolio")
    store.commit()
    source = legacy_db.with_name("sweep.db")
    assert legacy.copy_sweep(store, source) == {"elevated": 2, "held": 1, "copied": 1}
    assert legacy.copy_sweep(store, source)["copied"] == 0
    (alert,) = store.alerts()
    assert alert["kind"] == "disclosure:item_removed"
    assert str(alert["body"]).startswith("Legacy disclosure change 1 (FY 2025): Item 1C removed.")
