"""Register on-disk earnings transcripts as `documents` + `transcripts` + `transcript_segments`.

Walks `transcripts/processed/` and `transcripts/raw/` for files matching
`<TICKER>_Q<N>_<YYYY>.{pdf,txt}`, computes sha256 (idempotency key), and emits:
  - one `documents` row (source_type='transcript_audio', doc_type='earnings_call_transcript'),
  - one `transcripts` row,
  - one `transcript_segments` row per detected speaker turn (preserves speaker names).

Period mapping is calendar-year by default; per-ticker overrides (VEEV/RBRK Jan FYE,
AMAT/TOL Oct FYE) share the filename calendar membership in `compute.fiscal_calendar`.
Speaker detection uses explicit regex patterns. It makes no LLM calls.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import sys
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import NamedTuple, cast

from compute import evidence_snapshot
from compute.fiscal_calendar import (
    CALENDAR_YEAR,
    FILENAME_CALENDARS,
    calendar_id_from_fye,
    period_end_for,
)
from models.documents import DocType, FetchStatus, SourceType
from models.facts import FiscalPeriodType
from pipeline.transcript_acquisition import (
    AuthorizedTranscriptArtifact,
    read_authorized_transcript,
    require_persisted_authorized_transcript_artifact,
)
from provenance.selection import selected_transcripts_relation
from runtime.pdf_text import extract_pdf_text
from transcripts.acquisition_semantics import TranscriptProvider
from transcripts.source_reliability import choose_winner, classify_transcript_source

_FILENAME_RE = re.compile(
    r"^(?P<ticker>[A-Z][A-Z0-9.]*)_Q(?P<q>[1-4])_(?P<year>20\d{2})(?:__(?P<digest>[0-9a-f]{8}))?$"
)


@dataclass(frozen=True)
class ParsedFilename:
    ticker: str
    quarter_idx: int
    fiscal_year_label: int


@dataclass(frozen=True)
class PeriodMapping:
    period_end: datetime
    fiscal_period_type: FiscalPeriodType


def parse_transcript_filename(path: Path) -> ParsedFilename | None:
    """Match `<TICKER>_Q<N>_<YYYY>[__<sha8>].{pdf,txt}`. Returns None on miss."""
    m = _FILENAME_RE.match(path.stem)
    if m is None:
        return None
    return ParsedFilename(
        ticker=m.group("ticker"),
        quarter_idx=int(m.group("q")),
        fiscal_year_label=int(m.group("year")),
    )


def lookup_fiscal_year_end(conn: sqlite3.Connection, ticker: str) -> str | None:
    """Return `tracked_companies.fiscal_year_end` for `ticker`, or None if unavailable."""
    try:
        row = conn.execute(
            "SELECT fiscal_year_end FROM tracked_companies WHERE UPPER(ticker) = ? LIMIT 1",
            (ticker.upper(),),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None or row[0] is None:
        return None
    value = str(row[0]).strip()
    return value or None


def map_to_period(
    parsed: ParsedFilename,
    *,
    fiscal_year_end: str | None = None,
) -> PeriodMapping:
    """Resolve (ticker, Qn, year_label) to a calendar period_end and fiscal_period_type."""
    # Filename inputs historically reject invalid quarters with KeyError.
    if parsed.quarter_idx not in (1, 2, 3, 4):
        raise KeyError(parsed.quarter_idx)
    if parsed.ticker in FILENAME_CALENDARS:
        calendar = FILENAME_CALENDARS[parsed.ticker]
    elif fiscal_year_end:
        calendar = calendar_id_from_fye(fiscal_year_end)
    else:
        calendar = CALENDAR_YEAR
    endpoint = period_end_for(calendar, parsed.fiscal_year_label, parsed.quarter_idx)
    period_end = datetime.combine(endpoint, datetime.min.time())
    fiscal_period_type = FiscalPeriodType(f"Q{parsed.quarter_idx}")
    return PeriodMapping(period_end=period_end, fiscal_period_type=fiscal_period_type)


def sha256_of(path: Path) -> str:
    """sha256 of file bytes."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def read_transcript_text(path: Path) -> str:
    """Extract text from a transcript file (PDF or TXT). Raises on empty output."""
    if path.suffix.lower() == ".pdf":
        text = extract_pdf_text(path)
    elif path.suffix.lower() == ".txt":
        with open(path, encoding="utf-8") as f:
            text = f.read()
    else:
        raise ValueError(f"Unsupported transcript suffix: {path.suffix}")
    if not text.strip():
        raise ValueError(f"Empty text extracted from {path}")
    return text


def read_transcript_snapshot(path: Path, payload: bytes) -> str:
    """Extract transcript text from the exact bytes used for evidence identity."""
    if path.suffix.lower() == ".pdf":
        text = extract_pdf_text(payload)
    elif path.suffix.lower() == ".txt":
        text = payload.decode("utf-8")
    else:
        raise ValueError(f"Unsupported transcript suffix: {path.suffix}")
    if not text.strip():
        raise ValueError(f"Empty text extracted from {path}")
    return text


# Speaker patterns. Three conventions across the corpus:
#   (a) "...end of prior sentence.\n David Velez : Thank you, ..."        (NU IR PDFs)
#   (b) "...end.\n\nSundar Pichai\nThanks Jim, ..."                      (other PDFs)
#   (c) "...end.\nÉtienne Ricard, Analyst, BMO Capital Markets\n48m 5s"   (Google Finance Beta / Quartr)
# Required: name appears at line start (with optional leading whitespace) and is
# either (i) followed by a colon + whitespace (inline body, case a),
# (ii) followed by a newline (body next paragraph, case b), or
# (iii) followed by comma-delimited title/firm metadata ending at line end (case c).
# Real speaker names are multi-word ("Sundar Pichai", "Étienne Ricard", "C.C. Wei",
# "Luis von Ahn"), so we require >=2 tokens to exclude single-word sentence starters
# ("This:", "Studio", "Total"). "Operator" / "[Operator Instructions]" are handled
# by a separate pattern.
_LATIN_UPPER = "".join(
    chr(cp) for cp in range(0x0041, 0x0250) if unicodedata.category(chr(cp)) == "Lu"
)
_LATIN_LETTER = "".join(
    chr(cp) for cp in range(0x0041, 0x0250) if unicodedata.category(chr(cp)) in {"Lu", "Ll", "Lt"}
)
_NAME_FIRST_TOKEN = (
    rf"(?:[{_LATIN_UPPER}][{_LATIN_LETTER}'\-]+|[{_LATIN_UPPER}]\.(?:[{_LATIN_UPPER}]\.)?)"
)
_NAME_PARTICLE = r"(?:(?:von|van|de|del|della|der|la|le|da|di|du|dos|do)[ \t]+)"
_NAME_NEXT_TOKEN = (
    rf"(?:{_NAME_PARTICLE}?[{_LATIN_UPPER}][{_LATIN_LETTER}'\-]+\.?|[{_LATIN_UPPER}]\.)"
)
_SPEAKER_NAME_PATTERN = rf"{_NAME_FIRST_TOKEN}(?:[ \t]+{_NAME_NEXT_TOKEN}){{1,4}}"
_SPEAKER_META_PATTERN = (
    rf",[ \t]+[{_LATIN_UPPER}][^\n,?!;:]{{0,119}}"
    rf"(?:,[ \t]+[{_LATIN_LETTER}&][^\n,?!;:]{{0,119}}){{0,3}}"
)
_ALLOWED_META_DOT_SUFFIXES = (
    "Inc.",
    "Ltd.",
    "Corp.",
    "Co.",
    "LLC.",
    "LLP.",
    "PLC.",
    "Plc.",
    "plc.",
    "S.A.",
    "L.P.",
)
_PROSE_GREETING_PREFIXES = frozenset(
    {
        "Good",
        "Great",
        "Hello",
        "Hey",
        "Hi",
        "No",
        "Okay",
        "Please",
        "Sure",
        "Thank",
        "Thanks",
        "Welcome",
        "Yes",
    }
)
_OPERATOR_RE = re.compile(
    r"(?:^|\n)[ \t]*(?P<name>Operator|OPERATOR|\[Operator Instructions\])[ \t]*(?::[ \t]+|(?=\n|$))"
)
_SPEAKER_RE = re.compile(
    rf"(?:^|\n)[ \t]*(?P<name>{_SPEAKER_NAME_PATTERN})"
    rf"(?:(?P<meta>{_SPEAKER_META_PATTERN})[ \t]*(?=\n|$)|[ \t]*(?::[ \t]+|(?=\n|$)))"
)


def _valid_speaker_meta(meta: str | None) -> bool:
    """Reject comma-delimited prose fragments masquerading as title/firm headers."""
    if meta is None:
        return True
    stripped = meta.rstrip()
    if stripped.endswith(".") and not stripped.endswith(_ALLOWED_META_DOT_SUFFIXES):
        return False
    first_clause = stripped.lstrip(", \t").split(",", 1)[0].strip()
    first_word = first_clause.split(" ", 1)[0] if first_clause else ""
    return first_word not in _PROSE_GREETING_PREFIXES


def _normalize_speaker(name: str) -> str:
    """Collapse internal whitespace runs (PDF extraction artifact) and trim."""
    normalized = re.sub(r"\s+", " ", name).strip()
    if normalized == "[Operator Instructions]":
        return "Operator"
    return normalized


# Per-ticker whitelist of valid bare speaker headers (no structured title/firm
# metadata). Tickers whose legacy transcripts mention product names
# ("Wix Payments", "AI Mode", "YouTube Music") on their own line in capital-word
# form get false-positive speaker matches; restricting bare metadata-free
# headers to the known on-call executives cuts the noise. Validated structured
# `Name, Title` / `Name, Analyst, Firm` headers bypass this whitelist so CFOs,
# new executives, and sell-side analysts always segment cleanly. "Operator" is
# always allowed (distinct regex). Tickers absent from this map: no filter; all
# detected names accepted.
_KNOWN_SPEAKERS: dict[str, frozenset[str]] = {
    "WIX": frozenset(
        {
            "Avishai Abrahami",
            "Lior Shemesh",
            "Nir Zohar",
            "Maggie O'Donnell",
            "Maggie ODonnell",
        }
    ),
    "GOOG": frozenset(
        {
            "Sundar Pichai",
            "Anat Ashkenazi",
            "Philipp Schindler",
            "Ruth Porat",
            "Jim Friedland",
        }
    ),
}


def known_speakers_for(ticker: str) -> frozenset[str] | None:
    """Return the bare-header speaker whitelist for ticker, or None if unrestricted."""
    return _KNOWN_SPEAKERS.get(ticker.upper())


@dataclass(frozen=True)
class SpeakerTurn:
    speaker: str | None
    text: str


@dataclass(frozen=True)
class _SpeakerMatch:
    """A regex match for one speaker turn header."""

    name_start: int
    name_end: int
    body_start: int
    name: str


def segment_by_speaker(
    text: str, *, known_speakers: frozenset[str] | None = None
) -> list[SpeakerTurn]:
    """Split text into speaker turns; falls back to one anonymous turn if no speakers detected.

    If `known_speakers` is provided, bare metadata-free speaker headers whose
    normalized name is not in the set are dropped (their text merges into the
    prior turn). Headers with validated structured title/firm metadata (e.g.,
    `Name, Title` or `Name, Analyst, Firm`) bypass `known_speakers` because
    product names do not carry speaker metadata. "Operator" is always retained
    regardless of the whitelist.
    """
    matches: list[_SpeakerMatch] = []
    for m in _OPERATOR_RE.finditer(text):
        matches.append(
            _SpeakerMatch(
                name_start=m.start("name"),
                name_end=m.end("name"),
                body_start=m.end(),
                name=m.group("name"),
            )
        )
    for m in _SPEAKER_RE.finditer(text):
        meta = m.group("meta")
        if not _valid_speaker_meta(meta):
            continue
        ns = m.start("name")
        if any(sm.name_start == ns for sm in matches):
            continue
        has_structured_meta = bool((meta or "").strip())
        candidate = _normalize_speaker(m.group("name"))
        if (
            not has_structured_meta
            and known_speakers is not None
            and candidate not in known_speakers
        ):
            continue
        matches.append(
            _SpeakerMatch(
                name_start=ns,
                name_end=m.end("name"),
                body_start=m.end(),
                name=m.group("name"),
            )
        )
    matches.sort(key=lambda sm: sm.name_start)

    if not matches:
        stripped = text.strip()
        return [SpeakerTurn(speaker=None, text=stripped)] if stripped else []

    turns: list[SpeakerTurn] = []
    if matches[0].name_start > 0:
        prefix = text[: matches[0].name_start].strip()
        if prefix:
            turns.append(SpeakerTurn(speaker=None, text=prefix))

    for i, sm in enumerate(matches):
        end = matches[i + 1].name_start if i + 1 < len(matches) else len(text)
        body = text[sm.body_start : end].strip()
        if body:
            turns.append(SpeakerTurn(speaker=_normalize_speaker(sm.name), text=body))
    return turns


# --------------------------------------------------------------------------
# Q&A section detection
# --------------------------------------------------------------------------
#
# Earnings transcripts come in two flavors:
#   (a) full call: prepared remarks + analyst Q&A
#   (b) prepared-remarks only: IR-published PDF that ends at the hand-off
#       ("Operator -- we are now ready for questions.") with no Q&A content.
#
# Downstream consumers (Say-Do extraction, analyst-question KPI mining,
# commitments tracker) silently produce worse output on (b). We detect which
# kind we have via three structural signals against established transcript
# conventions, then persist the verdict on `transcripts.has_qa_section`.
#
# All signals are regex against well-defined boundary markers. No fuzzy
# substring scoring, no LLM.

# CallStreet/FactSet PDFs print this exact uppercase header at the Q&A boundary.
_QA_HEADER_RE = re.compile(r"(?:^|\n)\s*QUESTION\s+AND\s+ANSWER\s+SECTION\b")

# CallStreet analyst-question tag, e.g. "<Q - Eric Cha - Goldman Sachs (Asia) LLC>".
# Real PDFs use em-dash (U+2014), en-dash (U+2013), or ASCII hyphen as the
# separator after `Q`. The Unicode dashes inside the character class below
# are deliberate; they are part of what we match against.
_QA_ANALYST_TAG_RE = re.compile("<Q[\\s\\u2013\\u2014\\-]")

# Operator analyst-introduction patterns. Multiple occurrences = multi-question
# Q&A section. Single occurrence may be the boilerplate "after speaker
# presentations there will be a question-and-answer session" preamble, so the
# threshold is >=2 distinct introductions of analyst questions.
_OPERATOR_ANALYST_INTRO_RE = re.compile(
    r"(?:(?:next|first|last|final)\s+question"
    r"(?:\s+(?:is\s+from|comes\s+from|will\s+come\s+from)|,\s*from\s+the\s+line\s+of)"
    r"|\bopen\s+the\s+line\s+for\b)",
    re.IGNORECASE,
)
_MIN_OPERATOR_INTROS_FOR_QA = 2

# Google Finance Beta / Quartr verbatim transcripts identify sell-side analyst
# turns with standalone comma-delimited headers such as:
#   "Brian Nowak, Analyst, Morgan Stanley"
#   "Étienne Ricard, Analyst, BMO Capital Markets"
#   "Chris Schott, Senior Analyst of US Diversified Biopharma, JPMorgan"
_QA_ANALYST_HEADER_RE = re.compile(
    rf"(?:^|\n)[ \t]*(?P<name>{_SPEAKER_NAME_PATTERN})"
    rf"(?P<meta>,[ \t]+(?:[{_LATIN_UPPER}][^\n,?!;:]{{0,119}})?\bAnalyst\b[^\n,?!;:]{{0,119}}"
    rf"(?:,[ \t]+[{_LATIN_LETTER}&][^\n,?!;:]{{0,119}}){{0,3}})[ \t]*(?=\n|$)"
)


class QASectionStatus(StrEnum):
    """Tri-state verdict on whether a transcript contains analyst Q&A.

    PRESENT  : structural signals confirm analyst Q&A content is in the doc.
    ABSENT   : no Q&A signals found; treat as prepared-remarks only.
    UNKNOWN  : text too short to make a determination (rare; e.g. stub files).
    """

    PRESENT = "present"
    ABSENT = "absent"
    UNKNOWN = "unknown"


# Below this length we cannot tell whether the file is a stub or genuinely
# prepared-only — both look the same. Real prepared-remarks transcripts are
# typically 15-25k chars, full calls 50-80k chars. 2000 chars is well below
# any genuine call but enough to flag obviously broken/empty inputs.
_MIN_TEXT_LEN_FOR_DETECTION = 2000


@dataclass(frozen=True)
class QADetectionResult:
    """Detailed verdict from `detect_qa_section`. `signals` enumerates which
    structural patterns fired — useful for diagnostics and for surfacing
    confidence to the orchestrator.
    """

    status: QASectionStatus
    signals: tuple[str, ...]


def detect_qa_section(text: str) -> QADetectionResult:
    """Inspect transcript text for analyst Q&A content.

    Looks for any of four structural signals:
      1. The CallStreet `QUESTION AND ANSWER SECTION` header.
      2. CallStreet `<Q – ...>` analyst speaker tags.
      3. >=2 operator analyst-introduction phrases ("next question is from X").
      4. Standalone analyst speaker header lines ("<Name>, ...Analyst..., <Firm>").

    Any single signal at the required threshold is sufficient for PRESENT.
    """
    if len(text) < _MIN_TEXT_LEN_FOR_DETECTION:
        return QADetectionResult(status=QASectionStatus.UNKNOWN, signals=())

    signals: list[str] = []
    if _QA_HEADER_RE.search(text):
        signals.append("qa_header")
    if _QA_ANALYST_TAG_RE.search(text):
        signals.append("analyst_tag")
    operator_intros = len(_OPERATOR_ANALYST_INTRO_RE.findall(text))
    if operator_intros >= _MIN_OPERATOR_INTROS_FOR_QA:
        signals.append(f"operator_intros={operator_intros}")
    if any(_valid_speaker_meta(m.group("meta")) for m in _QA_ANALYST_HEADER_RE.finditer(text)):
        signals.append("analyst_speaker_header")

    status = QASectionStatus.PRESENT if signals else QASectionStatus.ABSENT
    return QADetectionResult(status=status, signals=tuple(signals))


def find_existing_document_id(conn: sqlite3.Connection, sha256: str) -> int | None:
    """Idempotency: return documents.id if a row already exists with this sha256."""
    cur = conn.execute("SELECT id FROM documents WHERE sha256 = ? LIMIT 1", (sha256,))
    row = cur.fetchone()
    return int(row["id"]) if row is not None else None


def find_existing_transcript_id(conn: sqlite3.Connection, document_id: int) -> int | None:
    """Return transcripts.id linked to this document, or None if not yet parsed."""
    cur = conn.execute("SELECT id FROM transcripts WHERE document_id = ? LIMIT 1", (document_id,))
    row = cur.fetchone()
    return int(row["id"]) if row is not None else None


def _sqlite_datetime(value: datetime | None) -> str | None:
    """Match sqlite3's legacy datetime text format without its deprecated adapter."""
    return str(value) if value is not None else None


def _has_selection_lifecycle(conn: sqlite3.Connection) -> bool:
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(transcripts)").fetchall()}
    return {"is_active", "superseded_by_id"} <= columns


class PeriodTranscriptMatch(NamedTuple):
    """Current transcript metadata returned for a period-conflict check."""

    document_id: int
    transcript_id: int
    source: str | None
    segment_count: int
    has_qa_section: bool | None


def find_transcript_for_period(
    conn: sqlite3.Connection,
    *,
    ticker: str,
    fiscal_period_type: FiscalPeriodType,
    period_end: datetime,
) -> PeriodTranscriptMatch | None:
    """Return the one current transcript for this real-world call, or ``None``."""
    transcripts = selected_transcripts_relation(conn).sql
    row = conn.execute(
        f"SELECT id, document_id, source, has_qa_section FROM {transcripts} "  # nosec B608 -- trusted internal SQL shape; values remain bound
        "WHERE ticker = ? AND fiscal_period_type = ? AND period_end = ? LIMIT 1",
        (ticker, fiscal_period_type.value, _sqlite_datetime(period_end)),
    ).fetchone()
    if row is None:
        return None
    seg_count = conn.execute(
        "SELECT COUNT(*) FROM transcript_segments WHERE transcript_id = ?", (row["id"],)
    ).fetchone()[0]
    raw_has_qa = row["has_qa_section"]
    has_qa = None if raw_has_qa is None else bool(raw_has_qa)
    return PeriodTranscriptMatch(
        document_id=int(row["document_id"]),
        transcript_id=int(row["id"]),
        source=row["source"],
        segment_count=int(seg_count),
        has_qa_section=has_qa,
    )


def supersede_transcripts(
    conn: sqlite3.Connection,
    *,
    winner_transcript_id: int,
    loser_transcript_ids: list[int],
    superseded_at: datetime | None = None,
) -> None:
    """Make one transcript current while preserving every losing version."""
    loser_ids = sorted({item for item in loser_transcript_ids if item != winner_transcript_id})
    timestamp = _sqlite_datetime(superseded_at or datetime.now())
    selection_lifecycle = _has_selection_lifecycle(conn)
    for transcript_id in loser_ids:
        if selection_lifecycle:
            result = conn.execute(
                "UPDATE transcripts SET is_current = 0, is_active = 0, "
                "superseded_at = ?, superseded_by_transcript_id = ?, "
                "superseded_by_id = ? WHERE id = ?",
                (timestamp, winner_transcript_id, winner_transcript_id, transcript_id),
            )
        else:
            result = conn.execute(
                "UPDATE transcripts SET is_current = 0, superseded_at = ?, "
                "superseded_by_transcript_id = ? WHERE id = ?",
                (timestamp, winner_transcript_id, transcript_id),
            )
        if result.rowcount != 1:
            raise ValueError(f"No transcript with id={transcript_id} to supersede")
    if selection_lifecycle:
        result = conn.execute(
            "UPDATE transcripts SET is_current = 1, is_active = 1, "
            "superseded_at = NULL, superseded_by_transcript_id = NULL, "
            "superseded_by_id = NULL WHERE id = ?",
            (winner_transcript_id,),
        )
    else:
        result = conn.execute(
            "UPDATE transcripts SET is_current = 1, superseded_at = NULL, "
            "superseded_by_transcript_id = NULL WHERE id = ?",
            (winner_transcript_id,),
        )
    if result.rowcount != 1:
        raise ValueError(f"No transcript with id={winner_transcript_id} to promote")


def _index_source_hint(project_root: Path, ticker: str, year: int, quarter: int) -> str | None:
    """Best-effort provenance hint from `.tmp/transcript_index.json`.

    Singleton-per-(ticker,year,quarter): only reflects the LATEST registered
    fetch for that period, so it may describe a different file than the one
    being classified right now. Used only as the last resort before
    `unknown_legacy` — see `classify_transcript_source`'s priority order.
    """
    index_path = project_root / ".tmp" / "transcript_index.json"
    try:
        data = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    entry = data.get(f"{ticker}_{year}_Q{quarter}")
    if isinstance(entry, dict):
        entry = cast("dict[str, object]", entry)
        source = entry.get("source")
        if isinstance(source, str) and source:
            return source
    return None


def _resolve_source_hint(
    project_root: Path,
    parsed: ParsedFilename,
    authorized_artifact: AuthorizedTranscriptArtifact | None,
) -> str | None:
    """Prefer the transcript index hint, falling back to non-issuer receipt provenance."""
    hint = _index_source_hint(
        project_root, parsed.ticker, parsed.fiscal_year_label, parsed.quarter_idx
    )
    if hint is not None or authorized_artifact is None:
        return hint
    provider = authorized_artifact.authorization.request.provider
    if provider is TranscriptProvider.ISSUER_IR:
        return None
    return f"aggregator_{provider.value}"


@dataclass(frozen=True)
class PeriodConflictDecision:
    """Reliability decision against the current period transcript."""

    current_document_id: int | None
    current_transcript_id: int | None
    new_becomes_current: bool


def _resolve_period_conflict(
    conn: sqlite3.Connection,
    *,
    ticker: str,
    fiscal_period_type: FiscalPeriodType,
    period_end: datetime,
    new_source: str,
    new_segment_count: int,
    new_has_qa: bool | None = None,
    new_is_receipted_ir_doc: bool = False,
) -> PeriodConflictDecision:
    """Choose the current version without mutating or discarding evidence."""
    conflict = find_transcript_for_period(
        conn, ticker=ticker, fiscal_period_type=fiscal_period_type, period_end=period_end
    )
    if conflict is None:
        return PeriodConflictDecision(None, None, True)
    old_document_id, old_transcript_id, old_source, old_segment_count, old_has_qa = conflict
    old_is_receipted_ir_doc = True
    if new_is_receipted_ir_doc:
        from pipeline.commitment_scan_receipts import current_transcript_scan_binding

        old_doc_row = conn.execute(
            "SELECT source_type FROM documents WHERE id = ?",
            (old_document_id,),
        ).fetchone()
        old_source_type = None if old_doc_row is None else str(old_doc_row[0])
        old_is_receipted_ir_doc = (
            old_source_type == SourceType.IR_DOC.value
            and current_transcript_scan_binding(conn, old_transcript_id) is not None
        )
    replace = choose_winner(
        new_source=new_source,
        new_segment_count=new_segment_count,
        old_source=old_source,
        old_segment_count=old_segment_count,
        new_has_qa=new_has_qa,
        old_has_qa=old_has_qa,
        new_is_receipted_ir_doc=new_is_receipted_ir_doc,
        old_is_receipted_ir_doc=old_is_receipted_ir_doc,
    )
    sys.stderr.write(
        json.dumps(
            {
                "event": (
                    "transcript_period_conflict_supersede"
                    if replace
                    else "transcript_period_conflict_skip"
                ),
                "ticker": ticker,
                "fiscal_period_type": fiscal_period_type.value,
                "period_end": period_end.isoformat(),
                "new_source": new_source,
                "new_has_qa": new_has_qa,
                "new_segment_count": new_segment_count,
                "old_source": old_source,
                "old_has_qa": old_has_qa,
                "old_segment_count": old_segment_count,
                "old_document_id": old_document_id,
            }
        )
        + "\n"
    )
    return PeriodConflictDecision(
        current_document_id=old_document_id,
        current_transcript_id=old_transcript_id,
        new_becomes_current=replace,
    )


def _apply_period_conflict(
    conn: sqlite3.Connection,
    *,
    decision: PeriodConflictDecision,
    new_document_id: int,
    new_transcript_id: int,
) -> tuple[int, int, bool]:
    """Link supersession and return the winning document/transcript identifiers."""
    current_transcript_id = decision.current_transcript_id
    if current_transcript_id is None:
        return new_document_id, new_transcript_id, False
    current_document_id = decision.current_document_id
    if current_document_id is None:
        raise ValueError("Current transcript is missing its document identity")
    if decision.new_becomes_current:
        supersede_transcripts(
            conn,
            winner_transcript_id=new_transcript_id,
            loser_transcript_ids=[current_transcript_id],
        )
        return new_document_id, new_transcript_id, False
    supersede_transcripts(
        conn,
        winner_transcript_id=current_transcript_id,
        loser_transcript_ids=[new_transcript_id],
    )
    return current_document_id, current_transcript_id, True


def find_document_for_path(conn: sqlite3.Connection, doc_id: int) -> tuple[str, datetime | None]:
    """Return (ticker, period_end) for a document_id."""
    cur = conn.execute("SELECT ticker, period_end FROM documents WHERE id = ?", (doc_id,))
    row = cur.fetchone()
    if row is None:
        raise ValueError(f"No document with id={doc_id}")
    pe = row["period_end"]
    if isinstance(pe, str):
        pe = datetime.fromisoformat(pe)
    return (row["ticker"], pe)


def _insert_document(
    conn: sqlite3.Connection,
    *,
    ticker: str,
    file_path: Path,
    sha256: str,
    period_end: datetime,
    project_root: Path,
    source_type: SourceType = SourceType.TRANSCRIPT_AUDIO,
    source_url: str | None = None,
) -> int:
    """Insert one documents row; returns documents.id."""
    rel_path = str(file_path.relative_to(project_root)).replace("\\", "/")
    raw_size = file_path.stat().st_size
    cur = conn.execute(
        "INSERT INTO documents "
        "(ticker, source_type, doc_type, period_start, period_end, file_path, "
        " sha256, fetched_at, fetch_status, http_code, raw_bytes_size, source_url, "
        " parent_document_id) "
        "VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, NULL, ?, ?, NULL)",
        (
            ticker,
            source_type.value,
            DocType.EARNINGS_CALL_TRANSCRIPT.value,
            _sqlite_datetime(period_end),
            rel_path,
            sha256,
            _sqlite_datetime(datetime.now()),
            FetchStatus.OK.value,
            raw_size,
            source_url,
        ),
    )
    return int(cur.lastrowid) if cur.lastrowid is not None else 0


def _insert_transcript(
    conn: sqlite3.Connection,
    *,
    document_id: int,
    ticker: str,
    fiscal_period_type: FiscalPeriodType,
    period_end: datetime,
    has_qa_section: bool | None = None,
    source: str | None = None,
    is_current: bool = True,
    superseded_by_transcript_id: int | None = None,
) -> int:
    """Insert one transcripts row; returns transcripts.id.

    `has_qa_section` is the tri-state Q&A verdict from `detect_qa_section`
    flattened to bool|None: PRESENT->True, ABSENT->False, UNKNOWN->None.
    `source` is the provenance label from `classify_transcript_source` —
    the reliability-ranked idempotency guard's discriminating field.
    """
    version_number = int(
        conn.execute(
            "SELECT COALESCE(MAX(version_number), 0) + 1 FROM transcripts "
            "WHERE ticker = ? AND fiscal_period_type = ? AND period_end = ?",
            (ticker, fiscal_period_type.value, _sqlite_datetime(period_end)),
        ).fetchone()[0]
    )
    if is_current and superseded_by_transcript_id is not None:
        raise ValueError("A current transcript cannot have a supersession target")
    if not is_current and superseded_by_transcript_id is None:
        raise ValueError("A historical transcript requires a supersession target")
    superseded_at = None if is_current else _sqlite_datetime(datetime.now())
    selection_lifecycle = _has_selection_lifecycle(conn)
    values = (
        document_id,
        ticker,
        fiscal_period_type.value,
        _sqlite_datetime(period_end),
        has_qa_section,
        source,
        version_number,
        int(is_current),
        _sqlite_datetime(datetime.now()),
        superseded_at,
        superseded_by_transcript_id,
    )
    if selection_lifecycle:
        cur = conn.execute(
            "INSERT INTO transcripts "
            "(document_id, ticker, call_date, fiscal_period_type, period_end, "
            "source_url, has_qa_section, source, version_number, is_current, recorded_at, "
            "superseded_at, superseded_by_transcript_id, is_active, superseded_by_id) "
            "VALUES (?, ?, NULL, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (*values, int(is_current), superseded_by_transcript_id),
        )
    else:
        cur = conn.execute(
            "INSERT INTO transcripts "
            "(document_id, ticker, call_date, fiscal_period_type, period_end, "
            "source_url, has_qa_section, source, version_number, is_current, recorded_at, "
            "superseded_at, superseded_by_transcript_id) "
            "VALUES (?, ?, NULL, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?)",
            values,
        )
    return int(cur.lastrowid) if cur.lastrowid is not None else 0


def qa_status_to_db_value(status: QASectionStatus) -> bool | None:
    """Flatten the tri-state enum to the bool|None storage representation."""
    if status is QASectionStatus.PRESENT:
        return True
    if status is QASectionStatus.ABSENT:
        return False
    return None


def _insert_segments(
    conn: sqlite3.Connection,
    *,
    transcript_id: int,
    turns: list[SpeakerTurn],
) -> int:
    """Bulk-insert transcript_segments rows."""
    insert_sql = (
        "INSERT INTO transcript_segments "
        "(transcript_id, seq, speaker, speaker_role, time_code_start, time_code_end, text) "
        "VALUES (?, ?, ?, NULL, NULL, NULL, ?)"
    )
    for seq, turn in enumerate(turns):
        conn.execute(insert_sql, (transcript_id, seq, turn.speaker, turn.text))
    return len(turns)


@dataclass(frozen=True)
class IngestResult:
    file_path: Path
    ticker: str
    period_end: datetime
    document_id: int
    transcript_id: int | None
    segment_count: int
    skipped_existing: bool
    qa_status: QASectionStatus = QASectionStatus.UNKNOWN
    qa_signals: tuple[str, ...] = ()
    source: str | None = None


def _ingest_one(
    conn: sqlite3.Connection,
    *,
    file_path: Path,
    project_root: Path,
    tracked_tickers: frozenset[str],
    commit: bool = True,
    snapshot_bytes: bytes | None = None,
    authorized_artifact: AuthorizedTranscriptArtifact | None = None,
) -> IngestResult | None:
    """Process one transcript file. Returns None for filename mismatches / out-of-scope tickers.

    A reliability-ranked period guard chooses the current representation.
    Every distinct byte version is retained; losing versions are linked to
    the winner with supersession metadata.
    """
    parsed = parse_transcript_filename(file_path)
    if parsed is None:
        return None
    if parsed.ticker not in tracked_tickers:
        return None

    sha = (
        hashlib.sha256(snapshot_bytes).hexdigest()
        if snapshot_bytes is not None
        else sha256_of(file_path)
    )
    existing = find_existing_document_id(conn, sha)
    period = map_to_period(parsed, fiscal_year_end=lookup_fiscal_year_end(conn, parsed.ticker))
    document_source_type = SourceType.TRANSCRIPT_AUDIO
    document_source_url: str | None = None
    if authorized_artifact is not None:
        request = authorized_artifact.authorization.request
        if (
            request.canonical_ticker != parsed.ticker
            or request.fiscal_year != parsed.fiscal_year_label
            or request.fiscal_quarter != parsed.quarter_idx
            or authorized_artifact.sha256 != sha
            or authorized_artifact.size_bytes
            != len(snapshot_bytes if snapshot_bytes is not None else file_path.read_bytes())
            or authorized_artifact.canonical_document_path.name != file_path.name
        ):
            raise ValueError("authorized transcript artifact does not match parsed evidence")
        document_source_type = request.source_type
        document_source_url = authorized_artifact.source_url

    if existing is not None:
        existing_transcript_id = find_existing_transcript_id(conn, existing)
        if existing_transcript_id is not None:
            return IngestResult(
                file_path=file_path,
                ticker=parsed.ticker,
                period_end=period.period_end,
                document_id=existing,
                transcript_id=existing_transcript_id,
                segment_count=0,
                skipped_existing=True,
            )
        text = (
            read_transcript_snapshot(file_path, snapshot_bytes)
            if snapshot_bytes is not None
            else read_transcript_text(file_path)
        )
        turns = segment_by_speaker(text, known_speakers=known_speakers_for(parsed.ticker))
        qa = detect_qa_section(text)
        source = classify_transcript_source(
            file_path,
            text,
            index_hint=_resolve_source_hint(project_root, parsed, authorized_artifact),
        )
        decision = _resolve_period_conflict(
            conn,
            ticker=parsed.ticker,
            fiscal_period_type=period.fiscal_period_type,
            period_end=period.period_end,
            new_source=source,
            new_segment_count=len(turns),
            new_has_qa=qa_status_to_db_value(qa.status),
            new_is_receipted_ir_doc=(
                authorized_artifact is not None and document_source_type is SourceType.IR_DOC
            ),
        )
        transcript_id = _insert_transcript(
            conn,
            document_id=existing,
            ticker=parsed.ticker,
            fiscal_period_type=period.fiscal_period_type,
            period_end=period.period_end,
            has_qa_section=qa_status_to_db_value(qa.status),
            source=source,
            is_current=decision.current_transcript_id is None,
            superseded_by_transcript_id=decision.current_transcript_id,
        )
        segment_count = _insert_segments(conn, transcript_id=transcript_id, turns=turns)
        winner_document_id, winner_transcript_id, skipped_existing = _apply_period_conflict(
            conn,
            decision=decision,
            new_document_id=existing,
            new_transcript_id=transcript_id,
        )
        if commit:
            conn.commit()
        return IngestResult(
            file_path=file_path,
            ticker=parsed.ticker,
            period_end=period.period_end,
            document_id=winner_document_id,
            transcript_id=winner_transcript_id,
            segment_count=0 if skipped_existing else segment_count,
            skipped_existing=skipped_existing,
            qa_status=qa.status,
            qa_signals=qa.signals,
            source=source,
        )

    text = (
        read_transcript_snapshot(file_path, snapshot_bytes)
        if snapshot_bytes is not None
        else read_transcript_text(file_path)
    )
    turns = segment_by_speaker(text, known_speakers=known_speakers_for(parsed.ticker))
    qa = detect_qa_section(text)
    source = classify_transcript_source(
        file_path,
        text,
        index_hint=_resolve_source_hint(project_root, parsed, authorized_artifact),
    )

    decision = _resolve_period_conflict(
        conn,
        ticker=parsed.ticker,
        fiscal_period_type=period.fiscal_period_type,
        period_end=period.period_end,
        new_source=source,
        new_segment_count=len(turns),
        new_has_qa=qa_status_to_db_value(qa.status),
        new_is_receipted_ir_doc=(
            authorized_artifact is not None and document_source_type is SourceType.IR_DOC
        ),
    )
    if not decision.new_becomes_current:
        # Preserve the lower-ranked fetch as a historical evidence version.
        winner_document_id = decision.current_document_id
        winner_transcript_id = decision.current_transcript_id
        assert winner_document_id is not None
        assert winner_transcript_id is not None
        losing_document_id = _insert_document(
            conn,
            ticker=parsed.ticker,
            file_path=file_path,
            sha256=sha,
            period_end=period.period_end,
            project_root=project_root,
            source_type=document_source_type,
            source_url=document_source_url,
        )
        losing_transcript_id = _insert_transcript(
            conn,
            document_id=losing_document_id,
            ticker=parsed.ticker,
            fiscal_period_type=period.fiscal_period_type,
            period_end=period.period_end,
            has_qa_section=qa_status_to_db_value(qa.status),
            source=source,
            is_current=False,
            superseded_by_transcript_id=winner_transcript_id,
        )
        _insert_segments(conn, transcript_id=losing_transcript_id, turns=turns)
        supersede_transcripts(
            conn,
            winner_transcript_id=winner_transcript_id,
            loser_transcript_ids=[losing_transcript_id],
        )
        if commit:
            conn.commit()
        return IngestResult(
            file_path=file_path,
            ticker=parsed.ticker,
            period_end=period.period_end,
            document_id=winner_document_id,
            transcript_id=winner_transcript_id,
            segment_count=0,
            skipped_existing=True,
            source=source,
        )

    document_id = _insert_document(
        conn,
        ticker=parsed.ticker,
        file_path=file_path,
        sha256=sha,
        period_end=period.period_end,
        project_root=project_root,
        source_type=document_source_type,
        source_url=document_source_url,
    )
    transcript_id = _insert_transcript(
        conn,
        document_id=document_id,
        ticker=parsed.ticker,
        fiscal_period_type=period.fiscal_period_type,
        period_end=period.period_end,
        has_qa_section=qa_status_to_db_value(qa.status),
        source=source,
        is_current=decision.current_transcript_id is None,
        superseded_by_transcript_id=decision.current_transcript_id,
    )
    segment_count = _insert_segments(conn, transcript_id=transcript_id, turns=turns)
    winner_document_id, winner_transcript_id, skipped_existing = _apply_period_conflict(
        conn,
        decision=decision,
        new_document_id=document_id,
        new_transcript_id=transcript_id,
    )
    if commit:
        conn.commit()
    return IngestResult(
        file_path=file_path,
        ticker=parsed.ticker,
        period_end=period.period_end,
        document_id=winner_document_id,
        transcript_id=winner_transcript_id,
        segment_count=0 if skipped_existing else segment_count,
        skipped_existing=skipped_existing,
        qa_status=qa.status,
        qa_signals=qa.signals,
        source=source,
    )


def ingest_evidence_file(
    conn: sqlite3.Connection,
    *,
    file_path: Path,
    allowed_root: Path,
    project_root: Path,
    tracked_tickers: frozenset[str] | None = None,
    document_id: int | None = None,
    authorized_artifact: AuthorizedTranscriptArtifact | None = None,
    commit: bool = True,
) -> IngestResult | None:
    """Capture, parse, and persist one evidence file as a single atomic operation.

    SHA computation and parsing use the same handle-bound byte snapshot. The
    pathname is revalidated before the savepoint is released so a concurrent
    replacement fails closed and rolls back all per-file writes.
    """
    if (tracked_tickers is None) == (document_id is None):
        raise ValueError("provide exactly one of tracked_tickers or document_id")
    if authorized_artifact is not None:
        if authorized_artifact.document_id != document_id:
            raise ValueError("authorized transcript artifact does not match document identity")
        require_persisted_authorized_transcript_artifact(
            conn,
            authorized_artifact,
            project_root=project_root,
            trusted_staging_root=project_root / ".tmp" / "transcript-acquisition",
        )
        snapshot_payload = read_authorized_transcript(
            conn,
            authorized_artifact,
            project_root=project_root,
            trusted_staging_root=project_root / ".tmp" / "transcript-acquisition",
        )
        snapshot_sha256 = authorized_artifact.sha256
    else:
        snap = evidence_snapshot.capture_snapshot(file_path, allowed_root)
        snapshot_payload = snap.payload
        snapshot_sha256 = snap.sha256
    savepoint = "transcript_evidence_ingest"
    conn.execute(f"SAVEPOINT {savepoint}")  # nosec B608 -- constant internal identifier
    try:
        if document_id is not None:
            row = conn.execute(
                "SELECT sha256 FROM documents WHERE id = ?", (document_id,)
            ).fetchone()
            recorded_sha = str(row["sha256"]) if row is not None and row["sha256"] else ""
            if re.fullmatch(r"[0-9a-f]{64}", recorded_sha) is None:
                raise evidence_snapshot.EvidenceSourceChangedError(
                    "document evidence receipt is missing or invalid"
                )
            if recorded_sha != snapshot_sha256:
                raise evidence_snapshot.EvidenceSourceChangedError(
                    "document evidence does not match its immutable receipt"
                )
            result: IngestResult | None = _ingest_existing_ir_transcript(
                conn,
                document_id=document_id,
                file_path=file_path,
                snapshot_bytes=snapshot_payload,
                commit=False,
            )
        else:
            assert tracked_tickers is not None
            result = _ingest_one(
                conn,
                file_path=file_path,
                project_root=project_root,
                tracked_tickers=tracked_tickers,
                snapshot_bytes=snapshot_payload,
                authorized_artifact=authorized_artifact,
                commit=False,
            )
        if authorized_artifact is not None:
            verified_payload = read_authorized_transcript(
                conn,
                authorized_artifact,
                project_root=project_root,
                trusted_staging_root=project_root / ".tmp" / "transcript-acquisition",
            )
            verified_sha = hashlib.sha256(verified_payload).hexdigest()
        else:
            verified_sha = evidence_snapshot.capture_snapshot(file_path, allowed_root).sha256
        if verified_sha != snapshot_sha256:
            raise evidence_snapshot.EvidenceSourceChangedError(
                "transcript evidence changed before transaction release"
            )
    except Exception:
        conn.execute(f"ROLLBACK TO {savepoint}")  # nosec B608
        conn.execute(f"RELEASE {savepoint}")  # nosec B608
        raise
    conn.execute(f"RELEASE {savepoint}")  # nosec B608
    if commit:
        conn.commit()
    return result


def _ingest_existing_ir_transcript(
    conn: sqlite3.Connection,
    *,
    document_id: int,
    file_path: Path,
    snapshot_bytes: bytes,
    commit: bool = True,
) -> IngestResult:
    """Backfill `transcripts` + `transcript_segments` for an already-ingested ir_transcript document.

    Used to wire up existing `documents WHERE doc_type='ir_transcript'` rows that were
    fetched but never parsed. Reads the file, segments by speaker, and links to the
    existing document_id. Skips if a transcripts row already exists for this document_id.
    """
    ticker, period_end = find_document_for_path(conn, document_id)
    existing_transcript_id = find_existing_transcript_id(conn, document_id)
    if existing_transcript_id is not None:
        return IngestResult(
            file_path=file_path,
            ticker=ticker,
            period_end=period_end if period_end is not None else datetime.min,
            document_id=document_id,
            transcript_id=existing_transcript_id,
            segment_count=0,
            skipped_existing=True,
        )
    if period_end is None:
        raise ValueError(
            f"Document {document_id} ({file_path.name}) has NULL period_end; cannot link transcript"
        )
    text = read_transcript_snapshot(file_path, snapshot_bytes)
    turns = segment_by_speaker(text, known_speakers=known_speakers_for(ticker))
    qa = detect_qa_section(text)
    fiscal_period_type = _infer_fiscal_period_type(period_end)
    source = classify_transcript_source(file_path, text, is_ir_transcript_doc=True)

    decision = _resolve_period_conflict(
        conn,
        ticker=ticker,
        fiscal_period_type=fiscal_period_type,
        period_end=period_end,
        new_source=source,
        new_segment_count=len(turns),
        new_has_qa=qa_status_to_db_value(qa.status),
    )
    if not decision.new_becomes_current:
        winner_document_id = decision.current_document_id
        winner_transcript_id = decision.current_transcript_id
        assert winner_document_id is not None
        assert winner_transcript_id is not None
        losing_transcript_id = _insert_transcript(
            conn,
            document_id=document_id,
            ticker=ticker,
            fiscal_period_type=fiscal_period_type,
            period_end=period_end,
            has_qa_section=qa_status_to_db_value(qa.status),
            source=source,
            is_current=False,
            superseded_by_transcript_id=winner_transcript_id,
        )
        _insert_segments(conn, transcript_id=losing_transcript_id, turns=turns)
        supersede_transcripts(
            conn,
            winner_transcript_id=winner_transcript_id,
            loser_transcript_ids=[losing_transcript_id],
        )
        if commit:
            conn.commit()
        return IngestResult(
            file_path=file_path,
            ticker=ticker,
            period_end=period_end,
            document_id=winner_document_id,
            transcript_id=winner_transcript_id,
            segment_count=0,
            skipped_existing=True,
            source=source,
        )

    transcript_id = _insert_transcript(
        conn,
        document_id=document_id,
        ticker=ticker,
        fiscal_period_type=fiscal_period_type,
        period_end=period_end,
        has_qa_section=qa_status_to_db_value(qa.status),
        source=source,
        is_current=decision.current_transcript_id is None,
        superseded_by_transcript_id=decision.current_transcript_id,
    )
    segment_count = _insert_segments(conn, transcript_id=transcript_id, turns=turns)
    winner_document_id, winner_transcript_id, skipped_existing = _apply_period_conflict(
        conn,
        decision=decision,
        new_document_id=document_id,
        new_transcript_id=transcript_id,
    )
    if commit:
        conn.commit()
    return IngestResult(
        file_path=file_path,
        ticker=ticker,
        period_end=period_end,
        document_id=winner_document_id,
        transcript_id=winner_transcript_id,
        segment_count=0 if skipped_existing else segment_count,
        skipped_existing=skipped_existing,
        qa_status=qa.status,
        qa_signals=qa.signals,
        source=source,
    )


def _infer_fiscal_period_type(period_end: datetime) -> FiscalPeriodType:
    """Map a period_end month to its calendar/fiscal quarter.

    Covers calendar-year filers (Mar/Jun/Sep/Dec), Jan-FYE filers (Apr/Jul/Oct/Jan),
    and Oct-FYE filers (Jan/Apr/Jul/Oct) — i.e. all FYE patterns currently in scope.
    """
    month_to_quarter = {
        3: FiscalPeriodType.Q1,
        6: FiscalPeriodType.Q2,
        9: FiscalPeriodType.Q3,
        12: FiscalPeriodType.Q4,
        4: FiscalPeriodType.Q1,
        7: FiscalPeriodType.Q2,
        10: FiscalPeriodType.Q3,
        1: FiscalPeriodType.Q4,
    }
    if period_end.month not in month_to_quarter:
        raise ValueError(
            f"Cannot infer fiscal_period_type from period_end month={period_end.month}; "
            f"add an explicit mapping for non-standard quarter-end."
        )
    return month_to_quarter[period_end.month]
