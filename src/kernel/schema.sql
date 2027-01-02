-- Counterread kernel schema, latest version (store.SCHEMA_VERSION). Older files move
-- forward through store.MIGRATIONS; this file always creates the latest version.
-- Every AGENTS.md financial-fact invariant field is a column on `facts`.
-- Corrections add a row with `supersedes_id`; value columns never change and rows are never deleted.
-- Resolution is computed on read from facts, fact_decisions and a policy version; it is not stored.

CREATE TABLE issuers (
    id INTEGER PRIMARY KEY,
    ticker TEXT NOT NULL UNIQUE,
    name TEXT,
    list_type TEXT,
    instrument_type TEXT,
    filing_regime TEXT,
    accounting_standard TEXT,
    fiscal_year_end TEXT,
    ir_url TEXT,
    archived_at TEXT
);

CREATE TABLE metrics (
    key TEXT PRIMARY KEY,
    issuer_id INTEGER REFERENCES issuers(id),
    family TEXT NOT NULL CHECK (family IN ('financial', 'kpi')),
    label TEXT NOT NULL,
    unit TEXT,
    cadence TEXT,
    origin TEXT,
    notes TEXT,
    legacy_ref TEXT UNIQUE
);

CREATE TABLE documents (
    id INTEGER PRIMARY KEY,
    issuer_id INTEGER REFERENCES issuers(id),
    parent_id INTEGER REFERENCES documents(id) DEFERRABLE INITIALLY DEFERRED,
    source TEXT,
    kind TEXT,
    period_start TEXT,
    period_end TEXT,
    url TEXT,
    accession TEXT,
    filed_at TEXT,
    fetched_at TEXT,
    fetch_status TEXT,
    sha256 TEXT,
    byte_size INTEGER,
    source_path TEXT,
    blob_path TEXT,
    bytes_status TEXT NOT NULL DEFAULT 'not_attempted'
        CHECK (bytes_status IN ('not_attempted', 'copied', 'missing', 'hash_mismatch', 'no_hash')),
    quality_tier TEXT,
    legacy_ref TEXT UNIQUE
);
CREATE INDEX documents_issuer_period ON documents (issuer_id, period_end);
CREATE INDEX documents_sha256 ON documents (sha256);
CREATE INDEX documents_accession ON documents (accession);
CREATE INDEX documents_url ON documents (url);

CREATE TABLE passages (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES documents(id),
    kind TEXT NOT NULL,
    locator_json TEXT NOT NULL,
    speaker TEXT,
    text TEXT NOT NULL,
    cells_json TEXT,
    legacy_ref TEXT UNIQUE
);
CREATE INDEX passages_document ON passages (document_id);
CREATE VIRTUAL TABLE passages_fts USING fts5 (text, content='');

CREATE TABLE facts (
    id INTEGER PRIMARY KEY,
    issuer_id INTEGER NOT NULL REFERENCES issuers(id),
    metric_key TEXT NOT NULL REFERENCES metrics(key),
    metric_def_version TEXT,
    period_start TEXT,
    period_end TEXT,
    period_type TEXT,
    dims_json TEXT,
    value REAL,
    text_value TEXT,
    unit TEXT,
    currency TEXT,
    scale TEXT,
    basis TEXT,
    scope TEXT,
    raw_label TEXT,
    raw_value_text TEXT,
    excerpt TEXT,
    speaker TEXT,
    kind TEXT NOT NULL CHECK (kind IN ('reported', 'management_claim', 'consensus', 'derived')),
    formula_id TEXT,
    inputs_json TEXT,
    document_id INTEGER REFERENCES documents(id),
    passage_id INTEGER REFERENCES passages(id),
    evidence_ref TEXT,
    locator_json TEXT,
    extractor TEXT,
    extractor_version TEXT,
    confidence REAL,
    captured_at TEXT,
    status TEXT NOT NULL CHECK (status IN ('candidate', 'admitted', 'rejected', 'superseded')),
    reason_code TEXT,
    supersedes_id INTEGER REFERENCES facts(id) DEFERRABLE INITIALLY DEFERRED,
    legacy_ref TEXT UNIQUE
);
CREATE INDEX facts_lookup ON facts (issuer_id, metric_key, period_end);
CREATE INDEX facts_status ON facts (status);
CREATE INDEX facts_supersedes ON facts (supersedes_id);
CREATE INDEX facts_document ON facts (document_id);

CREATE TRIGGER facts_values_immutable
BEFORE UPDATE OF issuer_id, metric_key, metric_def_version, period_start, period_end, period_type,
    dims_json, value, text_value, unit, currency, scale, basis, scope, raw_label, raw_value_text,
    excerpt, speaker, kind, formula_id, inputs_json, document_id, evidence_ref, locator_json, extractor,
    extractor_version, captured_at, supersedes_id, legacy_ref
ON facts
BEGIN
    SELECT RAISE(ABORT, 'facts are append-only: add a superseding row');
END;

CREATE TRIGGER facts_never_deleted
BEFORE DELETE ON facts
BEGIN
    SELECT RAISE(ABORT, 'facts are append-only: add a superseding row');
END;

CREATE TABLE fact_decisions (
    id INTEGER PRIMARY KEY,
    issuer_id INTEGER REFERENCES issuers(id),
    metric_key TEXT,
    period_end TEXT,
    period_type TEXT,
    action TEXT NOT NULL,
    value REAL,
    unit TEXT,
    rationale TEXT,
    status TEXT,
    decided_by TEXT,
    decided_at TEXT,
    retired_at TEXT,
    payload_json TEXT,
    legacy_ref TEXT UNIQUE
);

CREATE TABLE coverage (
    id INTEGER PRIMARY KEY,
    issuer_id INTEGER NOT NULL REFERENCES issuers(id),
    period_end TEXT NOT NULL,
    document_kind TEXT NOT NULL,
    expected_at TEXT,
    acquisition_status TEXT NOT NULL,
    extraction_status TEXT NOT NULL,
    document_id INTEGER REFERENCES documents(id),
    reason_code TEXT,
    checked_at TEXT,
    UNIQUE (issuer_id, period_end, document_kind)
);

CREATE TABLE artifacts (
    id INTEGER PRIMARY KEY,
    issuer_id INTEGER REFERENCES issuers(id),
    kind TEXT NOT NULL,
    period_end TEXT,
    body_md TEXT NOT NULL,
    citations_json TEXT NOT NULL,
    input_sha256 TEXT NOT NULL,
    policy_version TEXT,
    model TEXT,
    prompt_version TEXT,
    verification TEXT NOT NULL,
    created_at TEXT NOT NULL,
    supersedes_id INTEGER REFERENCES artifacts(id),
    legacy_ref TEXT UNIQUE
);
CREATE INDEX artifacts_issuer_kind ON artifacts (issuer_id, kind, period_end);
-- One artifact per evidence hash (v8): saving the same inputs again returns the stored one.
CREATE UNIQUE INDEX artifacts_unique_input
    ON artifacts (issuer_id, kind, period_end, input_sha256);

CREATE TABLE runs (
    id INTEGER PRIMARY KEY,
    job TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    status TEXT NOT NULL,
    reason_code TEXT,
    detail_json TEXT
);
CREATE INDEX runs_job ON runs (job, id);

-- Dated market and model observations: prices, third-party consensus, FX, portfolio weights,
-- valuation multiples and DCF runs. None of it is company-reported, so it never enters `facts`
-- and cannot join a reported series. `kind` is the class and `publisher` the source; rows are
-- append-only and a correction supersedes. A daily close (`price:<T>`, `value` the plain close)
-- also carries the cash dividend per share that went ex on that day (`dividend`, 0 when none)
-- and the publisher's dividend-adjusted close as of the capture (`adj_close`); NULL means the
-- capture predates schema v6 or the publisher gave none.
CREATE TABLE series (
    id INTEGER PRIMARY KEY,
    series_key TEXT NOT NULL,
    ticker TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('price', 'consensus', 'fx', 'weight', 'valuation', 'dcf')),
    observed_on TEXT NOT NULL,
    period_end TEXT,
    value REAL,
    unit TEXT,
    currency TEXT,
    publisher TEXT NOT NULL,
    detail_json TEXT,
    captured_at TEXT NOT NULL,
    supersedes_id INTEGER REFERENCES series(id),
    dividend REAL,
    adj_close REAL,
    UNIQUE (series_key, observed_on, publisher, captured_at)
);
CREATE INDEX series_key_date ON series (series_key, observed_on);
CREATE INDEX series_ticker_kind ON series (ticker, kind, observed_on);
CREATE INDEX series_superseded ON series (supersedes_id) WHERE supersedes_id IS NOT NULL;

CREATE TRIGGER series_append_only
BEFORE UPDATE ON series
BEGIN
    SELECT RAISE(ABORT, 'series rows are append-only: add a superseding row');
END;

CREATE TRIGGER series_never_deleted
BEFORE DELETE ON series
BEGIN
    SELECT RAISE(ABORT, 'series rows are append-only: add a superseding row');
END;

CREATE TABLE thesis_checks (
    id INTEGER PRIMARY KEY,
    issuer_id INTEGER NOT NULL REFERENCES issuers(id),
    checked_at TEXT NOT NULL,
    line_key TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT,
    citations_json TEXT,
    artifact_id INTEGER REFERENCES artifacts(id),
    period_end TEXT,
    period_type TEXT,
    value REAL,
    thesis_sha256 TEXT,
    unit TEXT,  -- the rule's unit: `value` and `threshold` are both stated in it
    threshold REAL,  -- NULL, as `comparator` is, when the line states no single threshold
    comparator TEXT,
    soft INTEGER NOT NULL DEFAULT 0  -- 1: a watch signal, which never breaks the thesis
);
-- One current verdict per rule and period end (v8): a changed verdict replaces the stored one.
CREATE UNIQUE INDEX thesis_checks_unique_slot
    ON thesis_checks (issuer_id, period_end, line_key);

-- Governance records: investing tenets, affirmed portfolio limits (`constraint`), and open
-- red-team challenges (`question` with `detail.source = 'red_team'`). Investment decisions
-- live in the typed `decisions` table below.
CREATE TABLE journal (
    id INTEGER PRIMARY KEY,
    issuer_id INTEGER REFERENCES issuers(id),
    kind TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    legacy_ref TEXT UNIQUE,
    status TEXT NOT NULL DEFAULT 'open',  -- open | resolved | superseded | archived
    updated_at TEXT,
    ref_id INTEGER,  -- the row this one supersedes
    detail_json TEXT,  -- structured fields (tenet scope/state/because, red-team attack/response)
    author TEXT NOT NULL DEFAULT 'owner'  -- owner | agent
);

-- Ex-ante investment decisions and sizing targets. Active rows are append-only on ex-ante
-- identity columns (`decisions_ex_ante_immutable`), while `notes` accepts dated prefix-appends
-- only; rewriting a thesis inserts a superseding row (`supersedes_id`). Material unmatched
-- tracker fills arrive as `needs_why` grouped by `<TICKER>:<YYYY-MM>:<buy|sell>`.
CREATE TABLE decisions (
    id INTEGER PRIMARY KEY,
    issuer_id INTEGER REFERENCES issuers(id),
    decided_on TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('buy', 'add', 'trim', 'sell', 'hold', 'pass', 'size')),
    size_usd REAL,
    target_weight_pct REAL CHECK (
        target_weight_pct IS NULL OR (target_weight_pct >= 0.0 AND target_weight_pct <= 100.0)
    ),
    notes TEXT,
    source TEXT NOT NULL DEFAULT 'owner',
    fill_group TEXT UNIQUE,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('needs_why', 'active', 'superseded', 'archived')),
    supersedes_id INTEGER REFERENCES decisions(id),
    clarity_score REAL,
    clarity_json TEXT,
    graded_at TEXT,
    review_outcome TEXT CHECK (
        review_outcome IS NULL OR review_outcome IN (
            'earned_win', 'lucky_win', 'sound_process', 'unforced_error', 'early'
        )
    ),
    review_note TEXT,
    created_at TEXT NOT NULL,
    reviewed_at TEXT
);
CREATE INDEX decisions_issuer_date ON decisions (issuer_id, decided_on);
CREATE INDEX decisions_status ON decisions (status);
CREATE INDEX decisions_supersedes ON decisions (supersedes_id) WHERE supersedes_id IS NOT NULL;

CREATE TRIGGER decisions_ex_ante_immutable
BEFORE UPDATE OF issuer_id, decided_on, action, notes, source, created_at, supersedes_id
ON decisions
WHEN OLD.status != 'needs_why'
  AND NOT (
      NEW.issuer_id IS OLD.issuer_id
      AND NEW.decided_on = OLD.decided_on
      AND NEW.action = OLD.action
      AND NEW.source = OLD.source
      AND NEW.created_at = OLD.created_at
      AND NEW.supersedes_id IS OLD.supersedes_id
      AND OLD.notes IS NOT NULL
      AND NEW.notes IS NOT NULL
      AND length(NEW.notes) > length(OLD.notes) + 1
      AND substr(NEW.notes, 1, length(OLD.notes) + 1) = OLD.notes || char(10)
  )
BEGIN
    SELECT RAISE(ABORT, 'active decisions are append-only: append a dated note or revise');
END;

CREATE TRIGGER decisions_never_deleted
BEFORE DELETE ON decisions
BEGIN
    SELECT RAISE(ABORT, 'decisions are append-only: archive or supersede');
END;

-- The owner's evaluation list and watchlist. The portfolio is issuers.list_type, synced
-- from the Portfolio Tracker (roster.py), never edited here.
CREATE TABLE owner_lists (
    issuer_id INTEGER NOT NULL REFERENCES issuers(id),
    list TEXT NOT NULL CHECK (list IN ('evaluation', 'watchlist')),
    added_at TEXT NOT NULL,
    note TEXT,
    author TEXT NOT NULL DEFAULT 'owner',
    legacy_ref TEXT UNIQUE,
    PRIMARY KEY (issuer_id, list)
);

CREATE TABLE conversations (
    id INTEGER PRIMARY KEY,
    scope TEXT,
    started_at TEXT NOT NULL
);

CREATE TABLE messages (
    id INTEGER PRIMARY KEY,
    conversation_id INTEGER NOT NULL REFERENCES conversations(id),
    role TEXT NOT NULL,
    body TEXT NOT NULL,
    citations_json TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE alerts (
    id INTEGER PRIMARY KEY,
    issuer_id INTEGER REFERENCES issuers(id),
    kind TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);

-- Dedicated append-only management guidance lane (v10): keeps forward guidance (whole-company
-- and segment/product) typed by accounting_basis, fx_basis, currency, and target_span instead
-- of overloading historical reported facts.
CREATE TABLE guidance (
    id INTEGER PRIMARY KEY,
    issuer_id INTEGER NOT NULL REFERENCES issuers(id),
    metric_key TEXT NOT NULL,
    segment_dim TEXT NOT NULL DEFAULT '',
    made_period_end TEXT NOT NULL,
    made_at TEXT,
    target_period_end TEXT NOT NULL,
    target_span TEXT NOT NULL CHECK (target_span IN ('quarter', 'half', 'year', 'multi_year')),
    comparator TEXT NOT NULL CHECK (comparator IN ('eq', 'gt', 'ge', 'lt', 'le', 'range')),
    low REAL NOT NULL,
    high REAL,
    unit TEXT NOT NULL DEFAULT '',
    currency TEXT,
    accounting_basis TEXT NOT NULL DEFAULT 'unspecified'
        CHECK (accounting_basis IN ('gaap', 'ifrs', 'non_gaap', 'ex_sbc', 'other_disclosed', 'unspecified')),
    fx_basis TEXT NOT NULL DEFAULT 'reported'
        CHECK (fx_basis IN ('reported', 'constant_currency')),
    document_id INTEGER REFERENCES documents(id),
    passage_id INTEGER REFERENCES passages(id),
    speaker TEXT,
    quote TEXT NOT NULL,
    fact_id INTEGER REFERENCES facts(id),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'superseded', 'rejected')),
    supersedes_id INTEGER REFERENCES guidance(id) DEFERRABLE INITIALLY DEFERRED,
    created_at TEXT NOT NULL
);
CREATE INDEX guidance_lookup ON guidance (issuer_id, metric_key, target_period_end, status);
CREATE INDEX guidance_made ON guidance (issuer_id, made_period_end);

CREATE TRIGGER guidance_values_immutable
BEFORE UPDATE OF issuer_id, metric_key, segment_dim, made_period_end, made_at,
    target_period_end, target_span, comparator, low, high, unit, currency,
    accounting_basis, fx_basis, document_id, passage_id, speaker, quote,
    fact_id, supersedes_id, created_at
ON guidance
BEGIN
    SELECT RAISE(ABORT, 'guidance rows are append-only: add a superseding row');
END;

CREATE TRIGGER guidance_never_deleted
BEFORE DELETE ON guidance
BEGIN
    SELECT RAISE(ABORT, 'guidance rows are append-only: mark superseded or rejected');
END;
