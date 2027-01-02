# Rubric: cohesion

Pass threshold: 0.85

Cross-artifact cohesion audit for one issuer across all available artifacts: the stored DCF
model, the pre-earnings brief, the post-earnings readout, and the research memo. The packet
holds the DCF summary, each active latest brief (stripped of model identifiers), and
deterministic Tier-1 code checks.

Tier-1 code checks (`C1`–`C6`, `C10`) already verify ungraded DCF links, single-snapshot parity,
superseded DCF lineage, raw basis mixing, pre-brief release cutoffs, price dates, and hygiene
leaks. Do not re-audit those mechanical rules here; focus on pure cross-artifact analytical
cohesion.

Score each facet from 0.00 to 1.00 in 0.25 increments. 1.00 is the standard in full, 0.75 has a
minor presentation gap that changes no decision, 0.50 has a real cross-artifact tension that an
owner must know, 0.25 has weak alignment, and 0.00 is the stated failure. Do not raise one facet
because another is strong.

## Facet: narrative_to_dcf_mapping [weight: 0.30] — Thesis narrative maps to DCF paths
1.00: The bull, base, and bear thesis drivers and downside risks in the research memo and
post-earnings readout map quantitatively to the DCF's operating, margin, CapEx, and
exit-multiple trajectories.
0.00: Prose describes a core thesis driver, headwind, or bear scenario that contradicts the
DCF's numerical path or exit returns without acknowledging the gap.

## Facet: basis_valid_valuation_alignment [weight: 0.25] — Directional valuation and basis match
1.00: Valuation conclusions, multiples, margins, and FCF bases match directionally and
consistently across the DCF and briefs under the explicit "Match" rule below.
0.00: Artifacts reach conflicting directional valuation conclusions from the same snapshot
without reconciliation, or mix incompatible economic bases in a way that distorts the thesis or
contradicts the model.

Explicit definition of "Match" (directional accuracy, not penny-matching):
- **Valuation conclusion & IRR**: Same directional investment takeaway (e.g., undervalued /
  fairly priced / expensive) and headline figures aligned within ±5% on fair value or ±100bp on
  IRR — or any wider gap explained by a dated market-price move or newer quarter.
- **Margins, multiples & FCF**: Same economic basis when compared directly (GAAP vs.
  ex-SBC/ex-D&A, owner UFCF vs. GAAP FCF, local vs. USD). Minor rounding (±50bp margin, ±0.5x
  multiple) is explicitly excluded and is NOT a finding. Flag only when mixing incompatible
  bases distorts the thesis or contradicts the model.
- **Breaks**: Explicit disclosure plus a concise reconciliation counts as a full match.

## Facet: near_term_bar_and_trigger_continuity [weight: 0.20] — Pre-brief bars carry into readout and DCF
1.00: Pre-earnings watch triggers and consensus/guidance bars carry cleanly into what the
post-earnings readout checks and resolves, and into the DCF Year-1 and remaining-quarter (Q4)
operating path.
0.00: A headline pre-brief trigger is silently dropped in the readout, or the near-term
growth/margin bar differs across artifacts without explanation.

## Facet: open_loop_and_red_team_closure [weight: 0.15] — Open loops and objections stay tracked
1.00: Prior open questions, thesis-break rules, verification items, and red-team objections
raised across earlier briefs or the research memo are carried forward, tested against new
evidence, and resolved or kept explicitly open with clear triggers.
0.00: Material open loops, thesis-break rules, or red-team objections disappear across artifacts
without resolution.

## Facet: management_credibility_and_epistemic_parity [weight: 0.10] — Consistent epistemic lanes
1.00: Management claims, call quotes, say-do track record, consensus estimates, and owner model
assumptions stay in consistent epistemic lanes across every document.
0.00: One artifact treats a management claim or model assumption as a verified reported fact
while another flags it as unproven or contradicted, or management positions conflict across
artifacts.

## Severity of a contradiction

- **P0**: Direct numerical, factual, basis, or thesis contradiction between artifacts that would
  mislead an investment decision (for example, incompatible economic bases distorting the thesis
  without disclosure, opposing directional valuation conclusions on the same snapshot, or
  contradictory operating trajectories presented as consistent).
- **P1**: Material analytical or narrative disconnect that a reasonable owner should reconcile
  before acting (for example, a major bear risk in the memo absent from the DCF bear case, a
  silently dropped pre-brief trigger in the readout, or an unresolved say-do contradiction).
- **P2**: Minor alignment or framing polish that does not alter the investment conclusion.

## Verdict

Code decides the verdict from deterministic Tier-1 checks, verified contradictions, and weighted
facet scores. The weighted score is the sum of each facet score times its weight:

- `coherent`: No Tier-1 block, no verified P0 or P1 contradiction, a cross-family judge with
  known authors, weighted score of 0.85 or more, and every facet scored 0.50 or more.
- `contradictions_found`: One or more Tier-1 blocks, one or more verified P0/P1 contradictions,
  weighted score below 0.85, or any facet scored below 0.50.
- `review_note`: Same-family or unknown-author review where no contradiction or score fault
  fired; never counts as independently `coherent`.
- `hold`: The judge call failed, the reply remained invalid or contained unverified quotes
  after one retry, or no auditable packet could be built.

A grade made before this rubric has 1-5 `X1`–`X6` dimensions. It keeps the rule it was made
with: every dimension 4.0 or more.
