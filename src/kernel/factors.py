"""``factors.*``: each holding's business-factor loadings and the book's factor vector.

A loading (0 to 1) says how much of a holding's case one driver in a small fixed taxonomy
explains (legacy ``risk_factors.py``, taxonomy v1), so two names with low price
correlation can still show as the same bet. One LLM call per name proposes up to five;
a label outside the taxonomy is dropped. The inputs are the owner's thesis and key driver
and the issuer's own business section; unchanged inputs are never sent again.

Loadings are model judgments, not company-reported facts, so they are ``series`` rows
(``kind`` ``weight``, key ``factor:<TICKER>:<factor>``). An owner edit is a row with
publisher ``owner``; a later model refresh never replaces it.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, cast

from kernel import issuers, portfolio, thesis
from kernel.store import KernelStore

TAXONOMY_VERSION = "v1"
PROMPT_VERSION = "kernel-factors@1"
PUBLISHER = "kernel.factors@1"
MAX_LOADINGS = 5
TAXONOMY: dict[str, str] = {
    "Brazil consumer credit": "Brazilian consumer lending, card or deposit-spread economics (Selic, BRL, household credit).",
    "LatAm consumer/FX": "Latin American consumer spending and currencies beyond credit: e-commerce, payments, travel.",
    "Mexico expansion": "A Mexico entry or scale-up (banking license, logistics, customer acquisition) still ramping.",
    "US enterprise IT budgets": "Enterprise software or IT spend: budget cycles, seat or consumption pricing, sales cycles.",
    "AI capex/data-volume": "Demand that scales with customers' AI adoption, data volume or AI agents.",
    "digital ad spend": "Digital advertising: marketer budgets, platform competition, ad-spend elasticity.",
    "global travel demand": "Consumer travel volume: flights, lodging, experiences.",
    "GLP-1/obesity reimbursement": "GLP-1 and obesity-drug volume, pricing or payer reimbursement.",
    "insulin/diabetes pricing": "Insulin and diabetes-care pricing and reimbursement, apart from GLP-1 growth.",
    "SMB web/e-commerce": "Small-business website, storefront or e-commerce tooling.",
    "rides/delivery marketplace": "A two-sided rides or delivery marketplace: supply economics, take rate, urban demand.",
    "alternative-asset fundraising": "Fee or carry revenue from alternative-asset fundraising and AUM growth.",
    "rates/duration": "Earnings sensitive to rate level or duration: financing cost, spread income, discount rates.",
    "cybersecurity/data-resilience": "Cybersecurity, backup or data-resilience software and security budgets.",
    "life sciences cloud software": "Software for pharma and life-sciences workflows (clinical, regulatory, quality).",
}
Writer = Callable[[str], str]


def _inputs(store: KernelStore, ticker: str, root: Path) -> tuple[str, str]:
    """(prompt context, its sha256): thesis, key driver and the business section."""
    owner = thesis.get(ticker, root)
    doc = owner.document if owner else {}
    issuer_id = store.issuer_id(ticker)
    business = ""
    if issuer_id is not None:
        for report in store.documents(issuer_id=issuer_id, kinds=["sec_annual_report"])[:1]:
            for row in store.passages(document_id=int(report["id"])):
                if (
                    json.loads(row["locator_json"] or "{}").get("item") == "1"
                    and len(business) < 4000
                ):
                    business += " " + str(row["text"])
    context = (
        f"Holding: {ticker} ({doc.get('name') or ticker})\n"
        f"Thesis: {doc.get('thesis') or '(no thesis on file)'}\n"
        f"Key driver: {doc.get('key_driver') or '(none)'}\n"
        f"Business section of the latest annual report: {business.strip()[:4000] or '(not fetched)'}\n"
    )
    digest = hashlib.sha256(f"{TAXONOMY_VERSION}|{PROMPT_VERSION}|{context}".encode()).hexdigest()
    return context, digest


def prompt(context: str) -> str:
    listed = "\n".join(f"- {label}: {meaning}" for label, meaning in TAXONOMY.items())
    return (
        "Map ONE equity holding onto a small, fixed taxonomy of business drivers.\n\n"
        f"{context}\nTaxonomy (copy a label exactly; never invent, rename or combine):\n{listed}\n\n"
        f"Return up to {MAX_LOADINGS} factors the holding is truly exposed to, each with a "
        "loading from 0 to 1 (how much of the case it explains; they need not sum to 1) and "
        "one sentence of rationale grounded in the text above. Return only this JSON array: "
        '[{"factor": "<label>", "loading": <0..1>, "rationale": "<sentence>"}]'
    )


def parse(text: str) -> list[dict[str, Any]]:
    """The model's array, keeping only taxonomy labels with a loading in [0, 1]."""
    start, end = text.find("["), text.rfind("]")
    loaded: object = json.loads(text[start : end + 1]) if 0 <= start < end else []
    out: list[dict[str, Any]] = []
    for item in cast(list[object], loaded) if isinstance(loaded, list) else []:
        if not isinstance(item, dict):
            continue
        entry = cast(dict[str, Any], item)
        loading = entry.get("loading")
        if (
            entry.get("factor") in TAXONOMY
            and isinstance(loading, int | float)
            and 0 <= loading <= 1
        ):
            out.append(
                {
                    "factor": entry["factor"],
                    "loading": float(loading),
                    "rationale": str(entry.get("rationale", ""))[:240],
                }
            )
    return out[:MAX_LOADINGS]


def _row(
    ticker: str, factor: str, loading: float, publisher: str, detail: dict[str, Any], stamp: str
) -> dict[str, Any]:
    return {
        "series_key": f"factor:{ticker}:{factor}",
        "ticker": ticker,
        "kind": "weight",
        "observed_on": stamp[:10],
        "period_end": None,
        "value": loading,
        "unit": "loading",
        "currency": None,
        "publisher": publisher,
        "detail_json": json.dumps({"factor": factor, **detail}, sort_keys=True),
        "captured_at": stamp,
        "supersedes_id": None,
    }


def current(store: KernelStore, ticker: str) -> dict[str, Any]:
    """Factor -> its latest series row; an owner row wins over any model row."""
    out: dict[str, Any] = {}
    latest_model = ""
    rows = [
        r
        for key in store.series_keys(ticker, "weight")
        if key.startswith("factor:")
        for r in store.series(key)
    ]
    for row in rows:
        if row["publisher"] != "owner":
            latest_model = max(latest_model, str(row["captured_at"]))
    for row in sorted(rows, key=lambda r: str(r["captured_at"])):
        factor = json.loads(row["detail_json"] or "{}").get("factor")
        owned = row["publisher"] == "owner"
        if owned or (
            str(row["captured_at"]) == latest_model
            and out.get(factor, {"publisher": ""})["publisher"] != "owner"
        ):
            out[factor] = row
    return {k: v for k, v in out.items() if v["value"]}


def refresh(
    store: KernelStore,
    ticker: str,
    writer: Writer,
    *,
    root: Path = thesis.DEFAULT_ROOT,
    model: str | None = None,
) -> dict[str, Any]:
    """Ask for loadings when the inputs changed; store them. Returns the status."""
    ticker = issuers.kernel_ticker(ticker)
    context, digest = _inputs(store, ticker, root)
    held = [r for r in current(store, ticker).values() if r["publisher"] != "owner"]
    if held and all(json.loads(r["detail_json"]).get("input_sha") == digest for r in held):
        return {"ticker": ticker, "status": "reused"}
    found = parse(writer(prompt(context)))
    if not found:
        return {"ticker": ticker, "status": "no_loadings"}
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    detail = {
        "input_sha": digest,
        "model": model,
        "prompt_version": PROMPT_VERSION,
        "taxonomy": TAXONOMY_VERSION,
    }
    rows = [
        _row(
            ticker,
            f["factor"],
            f["loading"],
            PUBLISHER,
            {**detail, "rationale": f["rationale"]},
            stamp,
        )
        for f in found
    ]
    store.add_series(rows)
    return {"ticker": ticker, "status": "saved", "factors": len(rows)}


def edit(
    store: KernelStore, ticker: str, factor: str, loading: float, note: str | None = None
) -> int:
    """The owner's loading for one factor (0 removes it); no model refresh replaces it."""
    if factor not in TAXONOMY or not 0 <= loading <= 1:
        raise ValueError(
            f"factor must be one of the taxonomy labels and loading 0 to 1: {factor!r}"
        )
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    return store.add_series(
        [_row(issuers.kernel_ticker(ticker), factor, loading, "owner", {"rationale": note}, stamp)]
    )[0]


def book_vector(store: KernelStore, rows: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Book weight x loading per factor, its top three names, and the weight covered, over the
    single names only: a fund or cash has no business-factor loading, so neither counts in the
    total. ``rows`` are the book's weight rows (the latest stored by default)."""
    from kernel import risk  # risk builds on this module

    held = portfolio.book(store)["weights"] if rows is None else rows
    weights = {
        t: float(r["value"])
        for t, r in held.items()
        if r["value"] and t not in risk.CASH and not risk.is_etf(t, r)
    }
    vector: dict[str, float] = {}
    names: dict[str, list[tuple[str, float]]] = {}
    covered = 0.0
    for ticker, weight in weights.items():
        loads = current(store, ticker)
        covered += weight if loads else 0.0
        for factor, row in loads.items():
            part = weight * float(row["value"])
            vector[factor] = vector.get(factor, 0.0) + part
            names.setdefault(factor, []).append((ticker, part))
    total = sum(weights.values())
    return {
        "vector": dict(sorted(vector.items(), key=lambda item: -item[1])),
        "top": {f: sorted(v, key=lambda item: -item[1])[:3] for f, v in names.items()},
        "covered_weight": covered,
        "total_weight": total,
        "covered_weight_pct": covered / total * 100 if total else None,
        "status": "unavailable"
        if not weights
        else "full"
        if covered >= total - 1e-9
        else "partial",
    }
