# Rubric: cohesion

Cross-artifact cohesion audit for one issuer across all available artifacts: the stored DCF
model, the pre-earnings brief, the post-earnings readout, and the research memo. The packet
holds the DCF summary, each latest brief (stripped of model identifiers), and deterministic
Tier-1 code checks.

Score each dimension from 1 to 5. Half points are allowed. 5 means the artifacts tell one
coherent, reconciled investment story; 4 has a minor presentation gap that changes no decision;
3 or lower means a real cross-artifact contradiction or unresolved tension exists. Do not raise
one dimension because another is strong.

## Dimension: X1 — Next-Quarter Bar & Trigger Alignment
5: The pre-earnings brief's watch triggers, consensus/guidance bars, and falsification thresholds
align cleanly with what the post-earnings readout actually checks and resolves, and with the
near-term path in the DCF.
3 or lower: A headline pre-brief trigger is silently dropped in the readout, or the near-term
growth/margin bar differs across artifacts without explanation.

## Dimension: X2 — Narrative & Downside vs DCF Paths
5: The bull, base, and bear operating narratives across the briefs and research memo map
quantitatively to the DCF's revenue growth, margin, capex, and exit-multiple trajectories.
Downside risks highlighted in prose are reflected in the bear case.
3 or lower: Prose describes a thesis driver, headwind, or bear scenario that contradicts the
DCF's numerical path or exit returns without acknowledging the gap.

## Dimension: X3 — Balance Sheet, Credit & Funding Coherence
5: Cash, debt, net leverage, share dilution/SBC, capex intensity, credit loss buffers, and
funding assumptions match across the DCF balance-sheet bridge and all prose artifacts.
3 or lower: Artifacts disagree on net cash/debt, share count, dilution, liquidity buffers, or
capital intensity in a way that alters enterprise or equity value.

## Dimension: X4 — Basis-Valid Valuation Critique
5: Every valuation multiple, margin, FCF figure, and peer comparison across the DCF and briefs
uses matching accounting and currency bases (or explicitly discloses and reconciles a basis
break), and valuation conclusions align across the DCF and brief Valuation sections.
3 or lower: Artifacts mix incompatible bases (for example GAAP vs ex-SBC/ex-D&A gross margin or
GAAP FCF vs adjusted/owner FCF) or reach conflicting valuation conclusions from the same
snapshot without reconciliation.

## Dimension: X5 — Management Position & Epistemic Parity
5: Management guidance, call quotes, and say-do credibility are represented consistently across
artifacts with proper epistemic lanes (reported actuals vs management claims vs consensus vs
owner model assumptions).
3 or lower: One artifact treats management guidance or a model assumption as a verified fact
while another flags it as unproven or contradicted, or management quotes/positions conflict
across artifacts.

## Dimension: X6 — Open Loop & Red-Team Closure
5: Open questions, verification items, thesis-break rules, and red-team objections raised in
prior briefs or the research memo are carried forward, tested against new evidence, and either
resolved or kept explicitly open with clear triggers.
3 or lower: Material open loops, red-team objections, or prior "what to verify" items disappear
across artifacts without resolution.

## Severity of a contradiction

- **P0**: Direct numerical, factual, basis, or thesis contradiction between artifacts that would
  mislead an investment decision (for example, ungraded DCF cited as cleared, incompatible metric
  bases compared directly without disclosure, conflicting net debt/share count, or opposing
  operating trajectories presented as consistent).
- **P1**: Material analytical or narrative disconnect that a reasonable owner should reconcile
  before acting (for example, a major bear risk in the memo absent from the DCF bear case, an
  unacknowledged pre-brief trigger in the readout, or an unresolved say-do contradiction).
- **P2**: Minor alignment or framing polish that does not alter the investment conclusion.

## Verdict

Code decides the verdict from deterministic Tier-1 checks, verified contradictions, and scores:

- `coherent`: No Tier-1 block, no verified P0 or P1 contradiction, and every dimension `X1`–`X6`
  scored 4.0 or higher.
- `contradictions_found`: One or more Tier-1 blocks, one or more verified P0/P1 contradictions,
  or any dimension scored below 4.0.
- `hold`: The judge call failed, the reply remained invalid or contained unverified quotes
  after one retry, or no auditable packet could be built.
