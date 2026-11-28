"""Staged MBI deep-dive synthesis packet, registered prompt, and GEPA reflection adapter.

Combines three deterministic pre-synthesis stages before drafting prose:
1. Reported SEC footnote and dilution ladders read from ``financial_facts`` via
   ``canonical_fact_relation``.
2. Verified Item 8 footnote disclosures read from ``footnote_facts``.
3. Structured driver sensitivities (``dcf.driver_model.DriverRanking``) and
   market-implied valuation levers (``dcf.reverse_valuation.ReverseValuation``).

The module registers a versioned ``PromptTemplate`` in ``llm.prompt_registry`` and
routes eval failure cases strictly on the TRAIN split into
``llm.prompt_reflect.reflect_and_rewrite`` so held-out test tickers never leak.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast

from dcf.driver_model import DriverRanking
from dcf.reverse_valuation import ReverseValuation
from llm.prompt_reflect import (
    FailureEvidence,
    Rewrite,
    StructCall,
    case_group_key,
    case_split,
    reflect_and_rewrite,
)
from llm.prompt_registry import PromptTemplate, RenderedPrompt, register
from llm.untrusted import spotlight
from provenance.financial_fact_resolution import canonical_fact_relation

FOOTNOTE_DILUTION_LINE_ITEMS: tuple[str, ...] = (
    "construction_in_progress",
    "unconditional_purchase_obligations",
    "purchase_obligations_due_next_12m",
    "remaining_performance_obligations",
    "unrecognized_sbc_expense",
    "unvested_rsu_shares",
    "rsu_granted_shares",
    "rsu_vested_shares",
    "cash_taxes_paid_rsu_withholding",
    "common_shares_outstanding",
)

DEEP_DIVE_PURPOSE = "deep_dive_analysis"
_TICKER_RX = re.compile(r"(?:research:|deep_dive_analysis/)([A-Z0-9.\-]+)[/]")


@dataclass(frozen=True, slots=True)
class ReportedLadderFact:
    """One latest SEC footnote or dilution ladder value resolved from canonical facts."""

    line_item: str
    period_end: str
    fiscal_period_type: str
    value: float
    unit: str
    currency: str | None


@dataclass(frozen=True, slots=True)
class StoredFootnoteDriver:
    """One verified row read from ``footnote_facts``."""

    period_end: str
    fact_type: str
    footnote_number: str | None
    amount: float | None
    currency: str | None
    unit: str | None
    due_period: str | None
    counterparty: str | None
    description_md: str
    source_excerpt: str


@dataclass(frozen=True, slots=True)
class DeepDiveDriverPacket:
    """Deterministic Stage-1 inputs handed into the MBI deep-dive prompt."""

    ticker: str
    review_date: str
    sec_ladders: tuple[ReportedLadderFact, ...]
    footnote_drivers: tuple[StoredFootnoteDriver, ...]
    driver_ranking: DriverRanking | None
    reverse_valuation: ReverseValuation | None
    coverage_gaps: tuple[str, ...]

    def to_markdown(self) -> str:
        """Render the structured pre-synthesis evidence packet as markdown."""
        lines: list[str] = [
            f"# Pre-Synthesis Driver Packet — {self.ticker} ({self.review_date})",
            "",
        ]
        lines.append("## Reported SEC Footnote & Dilution Ladders")
        if self.sec_ladders:
            lines.append("| Line Item | Period | Basis | Value | Unit |")
            lines.append("|---|---|---|---:|---|")
            for fact in self.sec_ladders:
                unit_label = f"{fact.currency + ' ' if fact.currency else ''}{fact.unit}".strip()
                lines.append(
                    f"| `{fact.line_item}` | {fact.period_end[:10]} | "
                    f"{fact.fiscal_period_type} | {fact.value:,.2f} | {unit_label} |"
                )
        else:
            lines.append("- unavailable: no admitted SEC footnote/dilution ladder facts in DB.")

        lines.extend(["", "## Verified Item 8 Footnote Drivers"])
        if self.footnote_drivers:
            for row in self.footnote_drivers:
                amt = (
                    f"{row.amount:,.1f} {row.currency or ''} {row.unit or ''}".strip()
                    if row.amount is not None
                    else "n/a"
                )
                note = row.footnote_number or "Note ?"
                lines.append(
                    f"- **{row.fact_type}** ({note}, {row.period_end[:10]}, amount={amt}): "
                    f"{row.description_md}"
                )
        else:
            lines.append("- unavailable: no persisted `footnote_facts` rows for ticker.")

        lines.extend(["", "## Driver Tree & Market-Implied Expectations (Reverse DCF)"])
        if self.driver_ranking is not None:
            lines.append(f"- Base model output: {self.driver_ranking.base_output:,.2f}")
            for eff in self.driver_ranking.effects:
                flag = "material" if eff.material else "minor"
                lines.append(
                    f"- Driver `{eff.driver}` ({flag}): adverse `{eff.adverse_label}` -> "
                    f"{eff.adverse_output:,.2f}; favourable `{eff.favourable_label}` -> "
                    f"{eff.favourable_output:,.2f}"
                )
            if (
                self.driver_ranking.joint_adverse_output is not None
                and self.driver_ranking.joint_favourable_output is not None
            ):
                lines.append(
                    f"- Joint material stress range: "
                    f"{self.driver_ranking.joint_adverse_output:,.2f} to "
                    f"{self.driver_ranking.joint_favourable_output:,.2f}"
                )
        else:
            lines.append("- Driver ranking: unavailable.")

        if self.reverse_valuation is not None:
            rv = self.reverse_valuation
            lines.append(
                f"- Valuation archetype `{rv.archetype}` ({rv.valuation_scope}): "
                f"live price {rv.price:,.2f} vs base value {rv.base_value_per_share_usd:,.2f}"
            )
            for lever in rv.levers:
                implied = (
                    f"{lever.implied_value:,.4g}" if lever.implied_value is not None else "n/a"
                )
                lines.append(
                    f"  - Market-implied `{lever.label}` ({lever.unit}): "
                    f"base={lever.base_value:,.4g}, implied={implied} [{lever.status}]"
                )
        else:
            lines.append("- Reverse valuation: unavailable.")

        lines.extend(["", "## Coverage Gaps"])
        if self.coverage_gaps:
            for gap in self.coverage_gaps:
                lines.append(f"- {gap}")
        else:
            lines.append("- None identified.")
        return "\n".join(lines)


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ? LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def _load_sec_ladders(
    conn: sqlite3.Connection, ticker: str, *, limit_per_item: int = 2
) -> tuple[ReportedLadderFact, ...]:
    if not _table_exists(conn, "financial_facts"):
        return ()
    relation_sql = canonical_fact_relation(conn, "financial_facts").sql
    placeholders = ",".join("?" * len(FOOTNOTE_DILUTION_LINE_ITEMS))
    rows = conn.execute(
        f"""
        SELECT line_item, period_end, fiscal_period_type, value, unit, currency
        FROM {relation_sql}
        WHERE UPPER(ticker) = ?
          AND line_item IN ({placeholders})
          AND value IS NOT NULL
        ORDER BY line_item ASC, period_end DESC
        """,  # nosec B608 -- fixed relation from canonical_fact_relation
        (ticker.upper(), *FOOTNOTE_DILUTION_LINE_ITEMS),
    ).fetchall()
    counts: dict[str, int] = {}
    out: list[ReportedLadderFact] = []
    for row in rows:
        item = str(row[0])
        if counts.get(item, 0) >= limit_per_item:
            continue
        counts[item] = counts.get(item, 0) + 1
        out.append(
            ReportedLadderFact(
                line_item=item,
                period_end=str(row[1]),
                fiscal_period_type=str(row[2] or ""),
                value=float(row[3]),
                unit=str(row[4] or ""),
                currency=str(row[5]) if row[5] is not None else None,
            )
        )
    return tuple(out)


def _load_footnote_drivers(
    conn: sqlite3.Connection, ticker: str, *, limit: int = 24
) -> tuple[StoredFootnoteDriver, ...]:
    if not _table_exists(conn, "footnote_facts"):
        return ()
    rows = conn.execute(
        """
        SELECT period_end, fact_type, footnote_number, amount, currency, unit,
               due_period, counterparty, description_md, source_excerpt
        FROM footnote_facts
        WHERE UPPER(ticker) = ?
        ORDER BY period_end DESC, id DESC
        LIMIT ?
        """,
        (ticker.upper(), limit),
    ).fetchall()
    return tuple(
        StoredFootnoteDriver(
            period_end=str(row[0]),
            fact_type=str(row[1]),
            footnote_number=str(row[2]) if row[2] is not None else None,
            amount=float(row[3]) if row[3] is not None else None,
            currency=str(row[4]) if row[4] is not None else None,
            unit=str(row[5]) if row[5] is not None else None,
            due_period=str(row[6]) if row[6] is not None else None,
            counterparty=str(row[7]) if row[7] is not None else None,
            description_md=str(row[8] or ""),
            source_excerpt=str(row[9] or ""),
        )
        for row in rows
    )


def build_deep_dive_packet(
    ticker: str,
    *,
    conn: sqlite3.Connection | None = None,
    review_date: str | None = None,
    driver_ranking: DriverRanking | None = None,
    reverse_valuation: ReverseValuation | None = None,
) -> DeepDiveDriverPacket:
    """Assemble the Stage-1 driver, footnote, and reverse-DCF packet fail-closed."""
    upper = ticker.strip().upper()
    resolved_date = review_date or datetime.now(UTC).date().isoformat()
    sec_ladders = _load_sec_ladders(conn, upper) if conn is not None else ()
    footnote_drivers = _load_footnote_drivers(conn, upper) if conn is not None else ()

    gaps: list[str] = []
    if conn is None:
        gaps.append("database connection unavailable; reported ladders and footnotes not loaded")
    else:
        if not sec_ladders:
            gaps.append(f"no admitted SEC footnote/dilution ladder facts in DB for {upper}")
        if not footnote_drivers:
            gaps.append(f"no verified Item 8 footnote_facts rows in DB for {upper}")
    if driver_ranking is None:
        gaps.append("structured DriverRanking unavailable; sensitivity ranking omitted")
    if reverse_valuation is None:
        gaps.append("ReverseValuation unavailable; market-implied lever solve omitted")

    return DeepDiveDriverPacket(
        ticker=upper,
        review_date=resolved_date,
        sec_ladders=sec_ladders,
        footnote_drivers=footnote_drivers,
        driver_ranking=driver_ranking,
        reverse_valuation=reverse_valuation,
        coverage_gaps=tuple(gaps),
    )


DEEP_DIVE_SYNTHESIS_TEMPLATE = register(
    PromptTemplate(
        template_id="deep_dive.synthesize",
        body=(
            "You are authoring an institutional deep-dive equity memo for {ticker} "
            "(review date: {review_date}).\n"
            "Match analytical depth to decision relevance while keeping all figures strictly "
            "anchored to verified sources and labeling estimates or unresolved gaps explicitly. "
            "Where a section calls for a bridge or table, show the arithmetic: each "
            "off-statement mechanic and each scenario must terminate in a numeric per-share or "
            "margin figure, not a qualitative description.\n\n"
            "Required sections and analytical standards:\n"
            "1. **Business Engine & Unit Economics Decomposition:** Disaggregate headline revenue "
            "and margin trends into observable business drivers (volume, pricing/ARPU, take rate, "
            "capacity, utilization, or segment mix) and reconcile driver changes against history "
            "with the quantified contribution of each.\n"
            "2. **Footnote-to-Model Linkage (numeric bridge required):** For each applicable "
            "off-income-statement mechanic in the packet (purchase obligations, "
            "construction-in-progress timing and depreciation useful-life shifts, RPO backlog, "
            "unrecognized SBC run-rate, RSU tax-withholding and share-dilution overhang, "
            "lease/divestiture comparatives), build an explicit line-item bridge carrying the "
            "disclosed figure through to its effect on forecast free cash flow, invested capital, "
            "diluted share count, and per-share intrinsic value. State the SBC annual run-rate "
            "and the resulting multi-year dilution in shares and in per-share terms; do not leave "
            "any mechanic qualitative.\n"
            "3. **Priced-In / Reverse-DCF Bridge (table required):** Present a reverse-DCF table "
            "solving for the multi-year operating path the current share price implies \u2014 at "
            "minimum the implied revenue CAGR and steady-state FCF margin/conversion \u2014 and "
            "state the WACC/discount rate and terminal multiple (or terminal growth) you use, "
            "with a one-line justification for each. Compare the implied path against your base, "
            "bull, and bear scenarios and rank driver sensitivities by per-share impact.\n"
            "4. **Steelman Counter-Case & Cross-Checks:** Articulate the strongest bearish/variant "
            "mechanism, name which observable metric over the next 1-4 quarters would refute your "
            "view and at what threshold, and benchmark against relevant peers or value-chain "
            "realities.\n"
            "5. **Grounding & Provenance Discipline:** Distinguish reported facts, management "
            "claims, calculations, and analyst assumptions. Every number in a bridge or table "
            "must trace to a source line or be tagged as your estimate. Never cite unverified "
            "numbers or treat missing disclosures as zero; flag a gap explicitly instead.\n\n"
            "=== PRE-SYNTHESIS DRIVER PACKET ===\n{driver_packet}\n\n"
            "=== PRIOR THESIS & BENCHMARK CONTEXT ===\n{prior_thesis}\n\n"
            "=== SPOTLIGHTED SOURCE CORPUS ===\n{evidence_corpus}"
        ),
        variables=("ticker", "review_date", "driver_packet", "prior_thesis", "evidence_corpus"),
        description="Stage-2 MBI-calibrated deep-dive synthesis prompt over Stage-1 driver packet",
    )
)


def render_deep_dive_prompt(
    packet: DeepDiveDriverPacket,
    *,
    prior_thesis: str,
    evidence_corpus: str,
    template: PromptTemplate = DEEP_DIVE_SYNTHESIS_TEMPLATE,
) -> RenderedPrompt:
    """Render the deep-dive synthesis prompt, spotlighting untrusted corpus text."""
    safe_corpus = (
        spotlight(evidence_corpus, source="SEC filings, transcripts, IR docs, and notes")
        if evidence_corpus.strip()
        else "(no additional untrusted source corpus supplied)"
    )
    return template.render(
        ticker=packet.ticker,
        review_date=packet.review_date,
        driver_packet=packet.to_markdown(),
        prior_thesis=prior_thesis.strip() or "(no prior thesis recorded)",
        evidence_corpus=safe_corpus,
    )


def _extract_ticker_from_case(case: dict[str, object]) -> str | None:
    for field_name in ("question", "case_id"):
        raw = str(case.get(field_name) or "")
        m = _TICKER_RX.search(raw)
        if m is not None:
            return m.group(1).upper()
    return None


def _parse_facet_scores(case: dict[str, object]) -> dict[str, float]:
    raw_actual = case.get("actual_json")
    parsed: object = None
    if isinstance(raw_actual, str) and raw_actual.strip():
        try:
            parsed = json.loads(raw_actual)
        except ValueError:
            parsed = None
    elif isinstance(raw_actual, Mapping):
        parsed = dict(cast("Mapping[object, object]", raw_actual))
    if not isinstance(parsed, dict):
        return {}
    facets_raw = cast("dict[str, object]", parsed).get("facet_scores")
    if not isinstance(facets_raw, dict):
        return {}
    out: dict[str, float] = {}
    for k, v in cast("dict[str, object]", facets_raw).items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[str(k)] = float(v)
    return out


def build_failure_evidence_from_eval_cases(
    cases: Sequence[dict[str, object]],
    *,
    purpose: str = DEEP_DIVE_PURPOSE,
    max_score: float = 0.85,
    min_facet_score: float = 0.75,
) -> tuple[tuple[FailureEvidence, ...], tuple[str, ...], tuple[str, ...]]:
    """Convert judged eval cases into TRAIN-only ``FailureEvidence`` items.

    Returns ``(train_failures, train_tickers, held_out_tickers)``. Held-out
    ``test`` split cases are excluded to preserve the GEPA evaluation barrier.
    """
    train_failures: list[FailureEvidence] = []
    train_tickers: set[str] = set()
    held_out_tickers: set[str] = set()

    for case in cases:
        case_id = str(case.get("case_id") or "")
        ticker = _extract_ticker_from_case(case)
        prompt_sha = str(case.get("golden_set_sha") or case_id)
        group_key = case_group_key(ticker, prompt_sha)
        split = case_split(purpose, group_key)
        if split == "test":
            held_out_tickers.add(ticker or group_key)
            continue
        if ticker:
            train_tickers.add(ticker)

        score_raw = case.get("score")
        score = float(score_raw) if isinstance(score_raw, (int, float)) else 0.0
        facets = _parse_facet_scores(case)
        weak_facets = [f"{k}={v:.2f}" for k, v in sorted(facets.items()) if v < min_facet_score]
        if score >= max_score and not weak_facets:
            continue

        rationale = str(case.get("judge_rationale") or "").strip()
        summary = (
            f"Case {case_id} scored {score:.2f}"
            + (f" (weak facets: {', '.join(weak_facets)})" if weak_facets else "")
            + (f". Judge rationale: {rationale}" if rationale else ".")
        )
        train_failures.append(FailureEvidence(prompt_sha=prompt_sha, ticker=ticker, text=summary))

    return (
        tuple(train_failures),
        tuple(sorted(train_tickers)),
        tuple(sorted(held_out_tickers)),
    )


@dataclass(frozen=True, slots=True)
class DeepDiveReflectionResult:
    """Outcome of running GEPA reflective prompt mutation over train-split gaps."""

    rewrite: Rewrite | None
    train_tickers: tuple[str, ...]
    held_out_tickers: tuple[str, ...]
    n_train_failures: int


def reflect_deep_dive_prompt(
    cases: Sequence[dict[str, object]],
    *,
    template: PromptTemplate = DEEP_DIVE_SYNTHESIS_TEMPLATE,
    purpose: str = DEEP_DIVE_PURPOSE,
    direction: str = (
        "Strengthen unit/driver decomposition, footnote-to-model cash-flow linkage, "
        "and explicit market-implied reverse-DCF expectations."
    ),
    struct: StructCall | None = None,
    max_score: float = 0.85,
    min_facet_score: float = 0.75,
) -> DeepDiveReflectionResult:
    """Run one GEPA reflection pass using TRAIN-split failures from ``deep_dive_analysis``."""
    failures, train_tickers, held_out_tickers = build_failure_evidence_from_eval_cases(
        cases,
        purpose=purpose,
        max_score=max_score,
        min_facet_score=min_facet_score,
    )
    if not failures:
        return DeepDiveReflectionResult(
            rewrite=None,
            train_tickers=train_tickers,
            held_out_tickers=held_out_tickers,
            n_train_failures=0,
        )
    rewrite = reflect_and_rewrite(
        template,
        purpose=purpose,
        evidence=failures,
        direction=direction,
        struct=struct,
    )
    return DeepDiveReflectionResult(
        rewrite=rewrite,
        train_tickers=train_tickers,
        held_out_tickers=held_out_tickers,
        n_train_failures=len(failures),
    )
