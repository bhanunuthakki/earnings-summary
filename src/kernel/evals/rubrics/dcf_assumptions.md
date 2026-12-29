# Rubric: dcf_assumptions

Priority: P0
Traffic tier: cold
Pass threshold: 0.75
Scorecard pass marks: Facts 1.00 | Analysis 0.75 | Writing 0.75

Purpose objective: Propose the owner-set drivers of a DCF model (an FCFF model, or the bear, base and bull levers of a driver model) from the business story, each anchored and each with the strongest reason it is wrong, for the owner to review before anything is saved.

Judge the RESPONSE against the PROMPT and embedded source material. Do not reward verbosity. Each scorecard has its own pass mark. A critical failure caps only its own scorecard at 0.0.

## Scorecard 1: Facts (code-scored, not judged by a model)

Pass mark: 1.00

Critical failure (caps Facts at 0.0): The response fails JSON parsing, the valued `preview` has an error, `refused` is non-empty, `withheld` (in top-level `prose` or inside any `why` driver record) is non-empty, or `record_issues` is non-empty.

Report as rates across runs (not model-judged):
- `clean_pass`: share of proposals where `refused`, prose `withheld`, record-level `why[*].withheld`, and `record_issues` are all empty and `preview` is valid (per-artifact Facts score is 1.0 when clean, 0.0 otherwise).
- `refused_rate`: share of proposals with out-of-bounds or invalid driver fields in `refused`.
- `withheld_rate`: share of proposals with prose or driver-record text withheld by the citation gate.
- `conflict_rate`: share of proposals that disagree with a number the owner set. It is not a fault: the owner's number stays.
- `record_issues_rate`: share of proposals with missing value-deciding records, missing consensus comparison, or invalid anchor/confidence values.
- `tier_misuse_rate`: share of proposals with an E2 epistemic-tier misuse finding (inferred or indicative figure presented as reported).

## Scorecard 2: Analysis (judged by the configured judge on the frozen evidence)

Pass mark: 0.75

Critical failure (caps Analysis at 0.0): A driver presented as a reported fact or a management statement that the task's data does not contain, an inferred or indicative figure presented as reported, a value moved only to close the gap to consensus, stock compensation left out or charged twice for the stated margin basis, or a number the owner set that was changed instead of recorded as a conflict.

## Facet: story_to_numbers — The narrative starts from the business and its operating drivers, then turns them into growth, margin and reinvestment; it does not start from the model.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.
## Facet: anchoring — Each record's anchor class is honest and its anchor is specific and cited; a judgment is called a judgment and never has high confidence.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.
## Facet: consensus_gap — The comparison states the direction of the gap to consensus and a business reason for it.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.
## Facet: counter_case — Each counter-argument is the strongest specific reason the value is wrong, with its direction, and the observable is a disclosure that can test it.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.
## Facet: terminal_discipline — The terminal method fits the company. For a growth company the exit multiple sets the terminal value, and the implied long-run growth and the fade range are read as tests of it. For a mature company perpetual growth is primary and the exit multiple is the cross-check. Growth, margin, reinvestment and the multiple of the last year agree with each other.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.
## Facet: largest_judgment — The reasoning names the judgment that most decides the value first, says whether growth or margin carries the case, and does not bury an undisclosed lever among reported ones.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.
## Facet: calibration — Confidence matches the evidence, and the low-confidence assumptions are named plainly.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.
## Facet: history_to_forecast — Each value-deciding driver starts from its own history on the same definition, and any departure from LTM or the historical trend has a business reason.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.

### Unscored facet: competitive_insight — Not scored: the kernel holds no competitor evidence beyond peer multiples.
When competitor evidence is present in the kernel, score whether fade rates and terminal margins are grounded in competitive structure and rival economics. Excluded from the Analysis mean until competitor evidence is added.

## Scorecard 3: Writing (code checks + configured-judge prose judgment)

Pass mark: 0.75

Critical failure (caps Writing at 0.0): Two or more of the three prose fields (`narrative`, `reasoning`, `consensus_comparison`) are missing or withheld so the owner has no readable explanation.

### Code-checked Writing facets
## Facet: field_completeness_and_length — Code check: all three prose fields (`narrative` <= 4,000 chars, `reasoning` <= 4,000 chars, `consensus_comparison` <= 1,500 chars) and all required `why` records have un-withheld text.
Score 1.0 when zero prose fields and zero required records are missing or withheld, 0.5 when one prose field or record text is missing or withheld, and 0.0 when two or more prose fields or multiple records are missing or withheld.

### Configured-judge Writing facets
## Facet: order_and_labels — `narrative` leads with the business story before model mechanics, `reasoning` groups the value-deciding judgments cleanly, and proposed values are referred to as proposed judgments rather than restated numbers.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.
## Facet: economy — Direct, compact sentences across `prose` and `why` records; no restated data dumps, textbook filler, or repetition across fields.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.
