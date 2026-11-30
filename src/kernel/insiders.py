"""``insiders.*``: SEC insider filings (Forms 4 and 5) for an issuer, and what they signal.

``sync`` reads the issuer's SEC submissions index and keeps each ownership filing since a
date (its XML by sha256, accession and SEC acceptance time), extracted to one
``insider_transaction`` passage per line (``extract.form4_rows``). ``activity`` sums open
market buys and sells over a window and names the signals legacy surfaced: a CEO or CFO
buying in the open market, and three or more insiders buying within 30 days. Canadian
SEDI filings are not fetched: legacy had only an adapter stub, never a fetcher.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any, cast

import requests

from kernel import acquire, extract
from kernel.store import KernelStore

FORMS = {"4", "4/A", "5", "5/A"}
SENIOR = ("chief executive", "ceo", "chief financial", "cfo")


def sync(
    store: KernelStore, ticker: str, *, since: str, cik: str | None = None
) -> dict[str, int | str]:
    """Keep the issuer's Form 4 and 5 filings since ``since`` that the kernel lacks."""
    counts: dict[str, int | str] = {"acquired": 0, "failed": 0}
    try:
        cik = cik or acquire.cik_for(ticker)
        if cik is None:
            return {"status": "cik_not_found"}
        loaded: object = json.loads(
            acquire.get(acquire.SEC_SUBMISSIONS_URL.format(cik=f"{int(cik):010d}"))
        )
    except (requests.RequestException, ValueError) as error:
        return {"status": f"fetch_failed:{type(error).__name__}"}
    submissions = cast(dict[str, Any], loaded) if isinstance(loaded, dict) else {}
    recent = cast(dict[str, list[str]], submissions.get("filings", {}).get("recent", {}))
    for i, form in enumerate(recent.get("form", [])):
        if form not in FORMS or recent["filingDate"][i] < since:
            continue
        accession = recent["accessionNumber"][i]
        if store.document_by_accession(accession) is not None:
            continue
        folder = acquire.SEC_ARCHIVE_URL.format(cik=int(cik), folder=accession.replace("-", ""))
        url = (
            folder + recent["primaryDocument"][i].rsplit("/", 1)[-1]
        )  # the raw XML, not the styled view
        try:
            content = acquire.get(url)
        except requests.RequestException:
            counts["failed"] = int(counts["failed"]) + 1
            continue
        accepted = recent["acceptanceDateTime"][i].replace(".000Z", "+00:00").replace("Z", "+00:00")
        # The index also lists filings where the company is the reporting owner of another
        # issuer's shares: kept by accession, never read as this company's insiders.
        own = extract.form4_issuer(content) == str(int(cik))
        got = acquire.store_bytes(
            store,
            ticker=ticker,
            source="sec_edgar",
            kind=extract.FORM4_KIND if own else acquire.OTHER_FILING_KIND,
            url=url,
            content=content,
            period_end=recent["reportDate"][i] or recent["filingDate"][i],
            filed_at=accepted,
            accession=accession,
        )
        if got.document_id is not None and not got.reused and own:
            extract.document(store, got.document_id)
            counts["acquired"] = int(counts["acquired"]) + 1
        elif not own:
            counts["other_issuer"] = int(counts.get("other_issuer", 0)) + 1
    return counts


def transactions(
    store: KernelStore, ticker: str, *, since: str | None = None
) -> list[dict[str, Any]]:
    """Insider transaction lines, newest first, each with its passage cite."""
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return []
    out: list[dict[str, Any]] = []
    for doc in store.documents(issuer_id=issuer_id, kinds=[extract.FORM4_KIND]):
        for passage in store.passages(document_id=int(doc["id"])):
            cells = json.loads(passage["cells_json"] or "{}")
            if since is None or str(cells.get("date") or "") >= since:
                out.append(
                    {**cells, "cite": f"[p:{passage['id']}]", "passage_id": int(passage["id"])}
                )
    return sorted(out, key=lambda row: str(row.get("date") or ""), reverse=True)


def shares(row: dict[str, Any]) -> float:
    try:
        return float(row.get("shares") or 0)
    except ValueError:
        return 0.0


def activity(store: KernelStore, ticker: str, *, today: dt.date, days: int = 90) -> dict[str, Any]:
    """Open-market buying and selling over ``days``, and the legacy conviction signals."""
    since = (today - dt.timedelta(days=days)).isoformat()
    rows = [r for r in transactions(store, ticker, since=since) if not r.get("derivative")]
    buys = [r for r in rows if r.get("code") == "P"]
    sells = [r for r in rows if r.get("code") == "S"]
    signals = [
        f"{r['owner']} ({r['title']}) bought in the open market on {r['date']} {r['cite']}"
        for r in buys
        if any(word in str(r.get("title") or "").lower() for word in SENIOR)
    ]
    for r in buys:
        start = dt.date.fromisoformat(str(r["date"])[:10])
        window = {
            b["owner"]
            for b in buys
            if 0 <= (dt.date.fromisoformat(str(b["date"])[:10]) - start).days <= 30
        }
        if len(window) >= 3:
            signals.append(
                f"{len(window)} insiders bought within 30 days from {r['date']} {r['cite']}"
            )
            break
    return {
        "since": since,
        "bought_shares": sum(shares(r) for r in buys),
        "sold_shares": sum(shares(r) for r in sells),
        "buys": len(buys),
        "sells": len(sells),
        "signals": signals,
        "lines": rows,
    }
