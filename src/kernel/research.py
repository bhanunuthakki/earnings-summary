"""``kernel research``: one gated research memo on a company from its own SEC reports.

The evidence is the issuer's latest annual report and any later 10-Q, as item-section passages
(business, risk factors, MD&A), its admitted annual and quarterly facts, and its dated
valuation rows. One membership call writes the memo; ``artifacts.save`` gates it (one
revision); the valuation section is code-written, as in readouts.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from kernel import acquire, artifacts, extract, facts, loop, market, thesis, valuation
from kernel.store import KernelStore

KIND = "research_memo"
PROMPT_VERSION = (
    "kernel-research@4"  # 4: 5Y/8Q financials, call Q&A, 2500-word cap; 3: owner bar, drivers table
)
# (report kind, part, item) -> evidence key and the passages it keeps (first N of the item).
SECTIONS = {
    ("sec_annual_report", "I", "1"): ("business", 10),
    ("sec_annual_report", "I", "1A"): ("risk_factors", 12),
    ("sec_annual_report", "II", "7"): ("annual_mdna", 10),
    ("sec_quarterly_report", "I", "2"): ("quarter_mdna", 10),
    ("sec_quarterly_report", "II", "1A"): ("quarter_risk_factors", 4),
}
YEARS, QUARTERS, CALL_TURNS = 5, 8, 20
Writer = Callable[[str, str], str]  # (prompt, ticker) -> Markdown


@dataclass
class Memo:
    ticker: str
    status: str  # saved | reused | refused | no_source
    artifact_id: int | None = None
    period_end: str | None = None
    acquired: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    failures: list[dict[str, str]] = field(default_factory=list[dict[str, str]])


def acquire_sources(store: KernelStore, ticker: str, today: dt.date) -> list[dict[str, Any]]:
    """The latest SEC reports and companyfacts, extracted; prices and consensus synced."""
    got = acquire.sec_reports(store, ticker=ticker, today=today)
    got.append(acquire.sec_sync(store, ticker=ticker, period_end=today.isoformat()))
    out = [
        asdict(a) | {"extract": a.document_id and extract.document(store, a.document_id).status}
        for a in got
    ]
    synced = market.sync(store, ticker, market.Yahoo(), today=today)
    return [*out, {"market": synced.status, "reasons": synced.reasons}]


def evidence(store: KernelStore, ticker: str, today: dt.date) -> dict[str, Any]:
    issuer_id = store.issuer_id(ticker)
    assert issuer_id is not None
    reports = store.documents(issuer_id=issuer_id, kinds=sorted(extract.REPORT_KINDS))
    latest = {
        kind: next((d for d in reports if d["kind"] == kind), None) for kind in extract.REPORT_KINDS
    }
    out: dict[str, Any] = {
        "ticker": ticker,
        "as_of": today.isoformat(),
        "sources": [],
        "sections": {},
    }
    for kind, doc in sorted(latest.items()):
        if doc is None:
            continue
        out["sources"].append({k: doc[k] for k in ("id", "kind", "period_end", "filed_at", "url")})
        for row in store.passages(document_id=int(doc["id"])):
            locator = json.loads(row["locator_json"] or "{}")
            key = SECTIONS.get((kind, locator.get("part"), locator.get("item")))
            if key is None:
                continue
            kept = out["sections"].setdefault(key[0], [])
            if len(kept) < key[1]:
                kept.append({"cite": f"[p:{row['id']}]", "text": row["text"]})
    found = facts.get(store, ticker, store.issuer_metric_keys(issuer_id)).facts
    ends = {
        prefix: sorted({f.period_end for f in found if (f.period_type or "").startswith(prefix)})[
            -n:
        ]
        for prefix, n in (("FY", YEARS), ("Q", QUARTERS))
    }
    out["financials"] = [
        {
            "cite": f.cite,
            "metric": f.metric_label or f.metric_key,
            "period_end": f.period_end,
            "period_type": f.period_type,
            "value": f.value,
            "unit": f.unit,
            "basis": f.basis,
        }
        for f in found
        if f.dims == "{}"
        and f.value is not None
        and f.period_end in ends["FY" if (f.period_type or "").startswith("FY") else "Q"]
    ]
    v = valuation.compute(store, ticker, today)
    out["valuation"] = {name: valuation.cited(row) for name, row in v.rows.items()}
    out["valuation_gaps"] = v.gaps
    calls = sorted(
        store.documents(issuer_id=issuer_id, kinds=["ir_transcript", "earnings_call_transcript"]),
        key=lambda d: (str(d["period_end"] or ""), int(d["id"])),
        reverse=True,
    )
    qa: list[dict[str, Any]] = []
    for doc in calls[:2]:
        turns = sorted(
            (r for r in store.passages(document_id=int(doc["id"])) if r["speaker"]),
            key=lambda r: int(r["id"]),
        )
        for row in turns[-CALL_TURNS:]:  # Q&A sits at the tail of an earnings call
            qa.append(
                {
                    "cite": f"[p:{row['id']}]",
                    "period_end": doc["period_end"],
                    "speaker": row["speaker"],
                    "text": row["text"],
                }
            )
    if qa:
        out["call_qa"] = qa
    return out


def prompt(bundle: dict[str, Any]) -> str:
    return (
        f"<skill>\n{loop.skill('research')}\n</skill>\n\n<evidence>\n"
        f"{json.dumps(bundle, indent=1, default=str)}\n</evidence>\n\nReturn only the memo in Markdown."
    )


def write(
    store: KernelStore, ticker: str, writer: Writer, *, today: dt.date, model: str | None
) -> Memo:
    ticker = ticker.upper()
    bundle = evidence(store, ticker, today)
    if not bundle["sections"]:
        return Memo(ticker, "no_source")
    period_end = str(max(s["period_end"] for s in bundle["sources"]))[:10]
    key = artifacts.input_hash([json.dumps(bundle, sort_keys=True, default=str)])
    issuer_id = int(store.issuer_id(ticker) or 0)
    same = store.artifact(kind=KIND, issuer_id=issuer_id, period_end=period_end, input_sha256=key)
    if same is not None:  # unchanged evidence (it is dated today): no new call
        return Memo(ticker, "reused", int(same["id"]), period_end)
    asked = prompt(bundle)
    priced = valuation.section(store, ticker, period_end, today)
    body = loop.assembled(store, ticker, period_end, writer(asked, ticker), priced)
    result = artifacts.SaveResult(saved=False)
    for attempt in range(2):
        result = artifacts.save(
            store,
            kind=KIND,
            ticker=ticker,
            period_end=period_end,
            body_md=body,
            input_sha256=key,
            model=model,
            prompt_version=PROMPT_VERSION,
            thesis=thesis.get(ticker),
        )
        if result.saved:
            status = "reused" if result.reused else "saved"
            return Memo(ticker, status, result.artifact_id, period_end)
        if attempt == 0:
            revised = writer(loop.revision(body, result.failures, asked, store=store), ticker)
            body = loop.assembled(store, ticker, period_end, revised, priced)
    return Memo(
        ticker, "refused", None, period_end, failures=[asdict(f) for f in result.failures][:20]
    )
