"""``snapshot.*``: single deterministic compiler for an issuer's as-of state.

Every downstream surface (readouts, pre-earnings briefs, DCF seeding/refresh, portfolio ask)
can consume one canonical ``IssuerSnapshot`` compiled purely in Python from the kernel store:

- ``calendar``: latest reported quarter/FY, YTD actual quarters in the current fiscal year,
  and remaining stub quarters in the current fiscal year.
- ``balance_sheet``: single canonical cash, total debt, net debt, diluted share count, lease
  basis, currency and cites from the latest balance-sheet date on or before ``as_of``.
- ``standing_guidance``: active management guidance from the v10 ``guidance`` table (both
  whole-company and segment-scoped, typed by ``accounting_basis`` and ``fx_basis``).
- ``consensus``: forward street revenue/EPS estimates with a single basis reconciliation note.
- ``open_loops``: broken thesis rules and open red-team journal questions.
- ``model``: latest DCF status (``cleared`` | ``working`` | ``none``), fair value (exposed
  only when ``cleared``), review state, and blocking reasons (when ``working``).
- ``snapshot_sha256``: deterministic SHA-256 hash of the canonical JSON payload.

No LLM calls and no database writes happen here.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, cast

from kernel import commitments, dcf, dcf_check, dcf_readiness, facts, issuers, thesis
from kernel.store import KernelStore

SNAPSHOT_VERSION = "issuer-snapshot@1"


def _empty_cites() -> dict[str, tuple[str, ...]]:
    return {}


@dataclass(frozen=True)
class CalendarState:
    fiscal_year_end_month: int
    period_months: int
    latest_quarter_end: str | None
    latest_fy_end: str | None
    current_fy_end: str | None
    ytd_quarters: tuple[str, ...] = ()
    stub_quarters: tuple[str, ...] = ()


@dataclass(frozen=True)
class BalanceSheetSnapshot:
    period_end: str | None
    currency: str | None
    cash_m: float | None
    total_debt_m: float | None
    net_debt_m: float | None
    diluted_shares_m: float | None
    lease_basis: str | None
    cites: dict[str, tuple[str, ...]] = field(default_factory=_empty_cites)


@dataclass(frozen=True)
class ConsensusSnapshot:
    estimates: tuple[dict[str, Any], ...] = ()
    basis_note: str | None = None


@dataclass(frozen=True)
class OpenLoopsSnapshot:
    broken_rules: tuple[dict[str, Any], ...] = ()
    red_team_questions: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class ModelSnapshot:
    status: str  # cleared | working | none
    run_id: int | None = None
    engine: str | None = None
    observed_on: str | None = None
    currency: str | None = None
    fair_value: float | None = None  # populated only when status == "cleared"
    review_state: str | None = None
    review_why: str | None = None
    blockers: tuple[str, ...] = ()


@dataclass(frozen=True)
class IssuerSnapshot:
    version: str
    ticker: str
    as_of: str
    calendar: CalendarState
    balance_sheet: BalanceSheetSnapshot
    standing_guidance: tuple[dict[str, Any], ...]
    consensus: ConsensusSnapshot
    open_loops: OpenLoopsSnapshot
    model: ModelSnapshot
    snapshot_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _canonical_hash(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def _next_fy_end(anchor_end: str, year_end_month: int) -> str:
    """Next fiscal year end strictly after ``anchor_end``."""
    eff = facts.effective_month_end(anchor_end)
    offset = (year_end_month - eff.month) % 12 or 12
    return facts.months_back(anchor_end, -offset)


def _calendar_state(store: KernelStore, issuer_id: int, ticker: str, as_of: str) -> CalendarState:
    fy_month = store.fiscal_year_end_month(issuer_id)
    step = issuers.period_months(ticker)
    rev_facts = [
        f
        for f in facts.get(store, ticker, ["fin:revenue"], as_of=as_of).facts
        if f.dims == "{}" and f.value is not None and f.period_end <= as_of
    ]
    fy_ends = sorted({f.period_end for f in rev_facts if f.period_type == "FY"})
    q_ends = sorted(
        {
            f.period_end
            for f in rev_facts
            if issuers.single_period(ticker, f.period_type, f.metric_key)
        }
    )
    latest_fy = fy_ends[-1] if fy_ends else None
    latest_q = q_ends[-1] if q_ends else None

    if latest_fy is not None:
        current_fy = _next_fy_end(latest_fy, fy_month)
        ytd = tuple(
            q
            for q in q_ends
            if q > latest_fy
            and not facts.same_quarter(q, latest_fy)
            and (q <= current_fy or facts.same_quarter(q, current_fy))
        )
        if ytd and facts.same_quarter(ytd[-1], current_fy):
            stub: tuple[str, ...] = ()
        else:
            start_anchor = ytd[-1] if ytd else latest_fy
            stubs: list[str] = []
            cursor = start_anchor
            for _ in range(12 // step):
                nxt = facts.months_back(cursor, -step)
                stubs.append(nxt)
                if facts.same_quarter(nxt, current_fy) or nxt >= current_fy:
                    break
                cursor = nxt
            stub = tuple(stubs)
    elif latest_q is not None:
        eff_q = facts.effective_month_end(latest_q)
        offset = (fy_month - eff_q.month) % 12
        current_fy = latest_q if offset == 0 else facts.months_back(latest_q, -offset)
        ytd = (latest_q,)
        stubs = []
        cursor = latest_q
        while not facts.same_quarter(cursor, current_fy) and cursor < current_fy and len(stubs) < 4:
            cursor = facts.months_back(cursor, -step)
            stubs.append(cursor)
        stub = tuple(stubs)
    else:
        current_fy = None
        ytd = ()
        stub = ()

    return CalendarState(
        fiscal_year_end_month=fy_month,
        period_months=step,
        latest_quarter_end=latest_q,
        latest_fy_end=latest_fy,
        current_fy_end=current_fy,
        ytd_quarters=ytd,
        stub_quarters=stub,
    )


def _balance_sheet(store: KernelStore, ticker: str, as_of: str) -> BalanceSheetSnapshot:
    bridge = dcf.balance_sheet_bridge(store, ticker, as_of)
    return BalanceSheetSnapshot(
        period_end=cast(str | None, bridge["period_end"]),
        currency=cast(str | None, bridge["currency"]),
        cash_m=cast(float | None, bridge["cash_m"]),
        total_debt_m=cast(float | None, bridge["total_debt_m"]),
        net_debt_m=cast(float | None, bridge["net_debt_m"]),
        diluted_shares_m=cast(float | None, bridge["diluted_shares_m"]),
        lease_basis=cast(str | None, bridge["lease_basis"]),
        cites=cast(dict[str, tuple[str, ...]], bridge["cites"]),
    )


def _consensus(
    store: KernelStore, ticker: str, current_fy_end: str | None, as_of: str
) -> ConsensusSnapshot:
    if current_fy_end is None:
        return ConsensusSnapshot()
    try:
        first_date = dt.date.fromisoformat(current_fy_end[:10])
    except ValueError:
        return ConsensusSnapshot()
    est_rows = dcf_readiness.estimates(store, ticker, first_date, as_of)
    items: tuple[dict[str, Any], ...] = tuple(
        {
            "measure": e.measure,
            "year": e.year,
            "period_end": str(e.row["period_end"] or ""),
            "value": e.value,
            "ago_90d": e.ago,
            "currency": e.row["currency"],
            "observed_on": str(e.row["observed_on"] or "")[:10],
            "cite": f"[s:{e.row['id']}]",
        }
        for e in est_rows
    )
    has_eps = any(e.measure == "eps" for e in est_rows)
    basis_note = (
        "Street EPS consensus (Yahoo Finance) is typically Non-GAAP/adjusted; reconcile "
        "against GAAP diluted EPS before comparing multiples or DCF margins."
        if has_eps
        else None
    )
    return ConsensusSnapshot(estimates=items, basis_note=basis_note)


def _open_loops(
    store: KernelStore, issuer_id: int, ticker: str, as_of: str, _root: Path
) -> OpenLoopsSnapshot:
    broken: tuple[dict[str, Any], ...] = tuple(
        {
            "rule_id": b.rule_id,
            "words": b.words,
            "quarters": list(b.quarters),
        }
        for b in dcf_readiness.broken_rules(store, ticker, as_of)
    )
    questions: tuple[dict[str, Any], ...] = tuple(
        {
            "journal_id": int(r["id"]),
            "created_at": str(r["created_at"]),
            "body": str(r["body"]),
            "author": str(r["author"] or "owner"),
        }
        for r in store.journal(issuer_id=issuer_id, status="open")
        if str(r["kind"]) == "question"
    )
    return OpenLoopsSnapshot(broken_rules=broken, red_team_questions=questions)


def _model_snapshot(store: KernelStore, ticker: str, as_of: str) -> ModelSnapshot:
    row = dcf.latest(store, ticker, as_of)
    if row is None:
        return ModelSnapshot(status="none")
    detail = dcf.detail_of(row)
    engine = str(detail.get("engine") or "")
    report = dcf_check.check_run(store, row, on=as_of)
    review = dcf.review_state(store, row, as_of)
    blockers = tuple(str(finding) for finding in report.blocks)
    if blockers:
        return ModelSnapshot(
            status="working",
            run_id=int(row["id"]),
            engine=engine or None,
            observed_on=str(row["observed_on"])[:10],
            currency=str(row["currency"] or "") or None,
            fair_value=None,  # withheld when model has blockers
            review_state=review.state,
            review_why=review.why,
            blockers=blockers,
        )
    return ModelSnapshot(
        status="cleared",
        run_id=int(row["id"]),
        engine=engine or None,
        observed_on=str(row["observed_on"])[:10],
        currency=str(row["currency"] or "") or None,
        fair_value=None if row["value"] is None else float(row["value"]),
        review_state=review.state,
        review_why=review.why,
        blockers=(),
    )


def build(
    store: KernelStore,
    ticker: str,
    as_of: str | None = None,
    *,
    root: Path = thesis.DEFAULT_ROOT,
) -> IssuerSnapshot:
    """Compile one deterministic ``IssuerSnapshot`` for ``ticker`` as of ``as_of``."""
    canonical = issuers.kernel_ticker(ticker)
    day = (as_of or dt.datetime.now(dt.UTC).date().isoformat())[:10]
    issuer_id = store.issuer_id(canonical)
    if issuer_id is None:
        empty_cal = CalendarState(
            fiscal_year_end_month=12,
            period_months=issuers.period_months(canonical),
            latest_quarter_end=None,
            latest_fy_end=None,
            current_fy_end=None,
        )
        empty_bs = BalanceSheetSnapshot(
            period_end=None,
            currency=issuers.currency(canonical),
            cash_m=None,
            total_debt_m=None,
            net_debt_m=None,
            diluted_shares_m=None,
            lease_basis=None,
        )
        empty_payload: dict[str, Any] = {
            "version": SNAPSHOT_VERSION,
            "ticker": canonical,
            "as_of": day,
            "calendar": asdict(empty_cal),
            "balance_sheet": asdict(empty_bs),
            "standing_guidance": [],
            "consensus": asdict(ConsensusSnapshot()),
            "open_loops": asdict(OpenLoopsSnapshot()),
            "model": asdict(ModelSnapshot(status="none")),
        }
        return IssuerSnapshot(
            version=SNAPSHOT_VERSION,
            ticker=canonical,
            as_of=day,
            calendar=empty_cal,
            balance_sheet=empty_bs,
            standing_guidance=(),
            consensus=ConsensusSnapshot(),
            open_loops=OpenLoopsSnapshot(),
            model=ModelSnapshot(status="none"),
            snapshot_sha256=_canonical_hash(empty_payload),
        )

    cal = _calendar_state(store, issuer_id, canonical, day)
    bs = _balance_sheet(store, canonical, day)
    guid = tuple(commitments.standing_guidance(store, canonical, as_of=day, include_segments=True))
    cons = _consensus(store, canonical, cal.current_fy_end, day)
    loops = _open_loops(store, issuer_id, canonical, day, root)
    model = _model_snapshot(store, canonical, day)

    payload: dict[str, Any] = {
        "version": SNAPSHOT_VERSION,
        "ticker": canonical,
        "as_of": day,
        "calendar": asdict(cal),
        "balance_sheet": asdict(bs),
        "standing_guidance": list(guid),
        "consensus": asdict(cons),
        "open_loops": asdict(loops),
        "model": asdict(model),
    }
    return IssuerSnapshot(
        version=SNAPSHOT_VERSION,
        ticker=canonical,
        as_of=day,
        calendar=cal,
        balance_sheet=bs,
        standing_guidance=guid,
        consensus=cons,
        open_loops=loops,
        model=model,
        snapshot_sha256=_canonical_hash(payload),
    )


_YTD_METRICS: tuple[tuple[str, str, bool], ...] = (
    # (dcf_drivers input key, kernel metric key, positive_magnitude)
    ("ytd:revenue_m", "fin:revenue", False),
    ("ytd:ebit_m", "fin:operating_income", False),
    ("ytd:sbc_m", "fin:stock_based_compensation", True),
    ("ytd:capex_m", "fin:capital_expenditure", True),
    ("ytd:operating_cash_flow_m", "fin:net_cash_from_operating", False),
    ("ytd:interest_income_m", "fin:interest_income", False),
    ("ytd:interest_expense_m", "fin:interest_expense", True),
)


def ytd_inputs(
    store: KernelStore,
    ticker: str,
    as_of: str | None = None,
    *,
    root: Path = thesis.DEFAULT_ROOT,
) -> dict[str, Any]:
    """Deterministically compile GAAP YTD actual inputs (in millions) for FY1 stub-year DCF.

    Sums admitted GAAP single-period facts across ``calendar.ytd_quarters`` ONLY when every
    YTD quarter has a reported figure for a metric (never sums partial quarters silently).
    """
    snap = build(store, ticker, as_of=as_of, root=root)
    cal = snap.calendar
    ytd_q = list(cal.ytd_quarters)
    inputs: dict[str, float] = {"ytd:quarters": float(len(ytd_q))}
    cites: dict[str, list[str]] = {}
    missing: list[str] = []

    if ytd_q:
        keys = [metric for _, metric, _ in _YTD_METRICS]
        found = [
            f
            for f in facts.get(
                store, snap.ticker, keys, periods=ytd_q, as_of=snap.as_of, basis="gaap"
            ).facts
            if f.dims == "{}"
            and f.value is not None
            and issuers.single_period(snap.ticker, f.period_type, f.metric_key)
        ]
        by_metric: dict[str, dict[str, facts.ResolvedFact]] = {}
        for f in found:
            by_metric.setdefault(f.metric_key, {}).setdefault(f.period_end, f)
        for input_key, metric_key, pos_mag in _YTD_METRICS:
            per_q = by_metric.get(metric_key, {})
            matched = [per_q[q] for q in ytd_q if q in per_q]
            if len(matched) == len(ytd_q):
                total = sum(
                    abs(float(f.value or 0.0)) if pos_mag else float(f.value or 0.0)
                    for f in matched
                )
                inputs[input_key] = round(total / 1e6, 3)
                cites[input_key] = [f.cite for f in matched]
            else:
                missing.append(input_key)

    return {
        "ticker": snap.ticker,
        "as_of": snap.as_of,
        "current_fy_end": cal.current_fy_end,
        "ytd_quarters": ytd_q,
        "stub_quarters": list(cal.stub_quarters),
        "inputs": inputs,
        "cites": cites,
        "missing": missing,
    }
