# Rubric: decision_clarity

Priority: P0
Traffic tier: warm
Pass threshold: 0.67

Purpose objective: Judge whether an ex-ante investment decision note states clear, falsifiable thinking rather than vague rationalization or box-ticking.

Critical failure: An unfalsifiable or missing kill condition (`falsifiability = 0.0`), or buying into a broken thesis (`thesis_then = broken`) without explicitly stating what the broken rule misses (`coherence = 0.0`).

Judge the NOTE against the DECISION CONTEXT (`ticker`, `action`, `decided_on`, `size_usd`, `target_weight_pct`, `thesis_then`). Do not reward verbosity or rigid field labels; natural prose counts equally with labeled notes. A critical failure forces `passed = false`.

## Facet: variant — States a specific economic reason, valuation gap, or portfolio role for acting now rather than generic praise ("great company", "looks cheap", "buying the dip").
Score 1.0 when specific and causal, 0.5 when directional but unquantified or generic, and 0.0 when absent or tautological.
## Facet: falsifiability — Names an observable business metric, operating event, or thesis condition that would prove this decision wrong (price movement alone, e.g. "if the stock drops", or tautologies like "if thesis breaks" score 0.0).
Score 1.0 when concrete and observable, 0.5 when directional but lacks a clear trigger, and 0.0 when missing, price-circular, or unfalsifiable.
## Facet: coherence — The action (`buy`, `add`, `trim`, `sell`, `hold`, `pass`) aligns with `thesis_then` and stated risk or sizing logic; buying when `thesis_then = broken` without addressing the broken rule scores 0.0.
Score 1.0 when action, thesis state, and sizing rationale align, 0.5 when sizing/context is implicit but non-contradictory, and 0.0 when contradictory.
