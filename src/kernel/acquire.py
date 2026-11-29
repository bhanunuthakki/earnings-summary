"""``acquire.*``: fetch issuer source bytes, keep them by sha256, record the document.

The caller names the source: a URL (an IR press release, slide deck or transcript) or the
issuer's SEC companyfacts snapshot. Discovery of URLs is the skill's job, not code's.
The same bytes fetched twice give one document. A failed fetch is recorded on
``coverage`` with a reason, never as an empty document.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.parse import urlparse

import requests

from kernel.store import KernelStore
from sec_identity import sec_user_agent

DEFAULT_USER_AGENT = "counterread-kernel/0.1 (+https://github.com/bhanunuthakki/earnings-summary)"
SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
# Issuer-published sources resolve at tier 0 (see facts._tier).
ISSUER_SOURCES = {"sec_xbrl", "ir_doc"}


@dataclass(frozen=True)
class Acquired:
    document_id: int | None
    reused: bool
    status: str  # acquired | reused | failed
    reason: str | None = None


def user_agent(url: str) -> str:
    """SEC asks for the operator's declared contact; other hosts get a generic agent."""
    host = urlparse(url).hostname or ""
    return (
        sec_user_agent() if host == "sec.gov" or host.endswith(".sec.gov") else DEFAULT_USER_AGENT
    )


def _get(url: str) -> bytes:
    response = requests.get(url, headers={"User-Agent": user_agent(url)}, timeout=60)
    response.raise_for_status()
    return response.content


def blobs_dir(db: Path) -> Path:
    return db.with_name(db.name + ".blobs")


def store_bytes(
    store: KernelStore,
    blobs: Path,
    *,
    ticker: str,
    source: str,
    kind: str,
    url: str,
    content: bytes,
    period_end: str | None,
    filed_at: str | None = None,
) -> Acquired:
    """Keep ``content`` by hash and record one document row (idempotent on the hash)."""
    issuer_id = store.ensure_issuer(ticker)
    digest = hashlib.sha256(content).hexdigest()
    existing = store.document_by_sha(issuer_id, digest)
    if existing is not None:
        return Acquired(int(existing["id"]), True, "reused")
    blobs.mkdir(parents=True, exist_ok=True)
    blob = blobs / digest
    if not blob.exists():
        blob.write_bytes(content)
    document_id = store.insert_one(
        "documents",
        {
            "issuer_id": issuer_id,
            "source": source,
            "kind": kind,
            "period_end": period_end,
            "url": url,
            "filed_at": filed_at,
            "fetched_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            "fetch_status": "ok",
            "sha256": digest,
            "byte_size": len(content),
            "blob_path": str(blob),
            "bytes_status": "copied",
            "quality_tier": "issuer" if source in ISSUER_SOURCES else None,
        },
    )
    return Acquired(document_id, False, "acquired")


def fetch(
    store: KernelStore,
    blobs: Path,
    *,
    ticker: str,
    url: str,
    kind: str,
    period_end: str,
    source: str = "ir_doc",
) -> Acquired:
    """``acquire.fetch``: one issuer document by URL."""
    try:
        content = _get(url)
    except requests.RequestException as error:
        return _failed(store, ticker, period_end, kind, f"fetch_failed:{type(error).__name__}")
    return store_bytes(
        store,
        blobs,
        ticker=ticker,
        source=source,
        kind=kind,
        url=url,
        content=content,
        period_end=period_end,
    )


def cik_for(ticker: str) -> str | None:
    loaded: object = json.loads(_get(SEC_TICKERS_URL))
    if not isinstance(loaded, dict):
        return None
    for entry in cast(dict[str, object], loaded).values():
        if isinstance(entry, dict):
            item = cast(dict[str, object], entry)
            if str(item.get("ticker", "")).upper() == ticker.upper():
                return f"{int(str(item['cik_str'])):010d}"
    return None


def sec_sync(
    store: KernelStore, blobs: Path, *, ticker: str, period_end: str, cik: str | None = None
) -> Acquired:
    """``acquire.sec_sync``: the issuer's SEC XBRL companyfacts snapshot."""
    kind = "sec_companyfacts_snapshot"
    try:
        cik = cik or cik_for(ticker)
        if cik is None:
            return _failed(store, ticker, period_end, kind, "cik_not_found")
        url = SEC_COMPANYFACTS_URL.format(cik=f"{int(cik):010d}")
        content = _get(url)
    except requests.RequestException as error:
        return _failed(store, ticker, period_end, kind, f"fetch_failed:{type(error).__name__}")
    return store_bytes(
        store,
        blobs,
        ticker=ticker,
        source="sec_xbrl",
        kind=kind,
        url=url,
        content=content,
        period_end=period_end,
    )


def _failed(store: KernelStore, ticker: str, period_end: str, kind: str, reason: str) -> Acquired:
    store.set_coverage(
        {
            "issuer_id": store.ensure_issuer(ticker),
            "period_end": period_end,
            "document_kind": kind,
            "acquisition_status": "failed",
            "extraction_status": "not_attempted",
            "document_id": None,
            "reason_code": reason,
            "checked_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        }
    )
    return Acquired(None, False, "failed", reason)
