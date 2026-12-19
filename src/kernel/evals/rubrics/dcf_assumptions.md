# Rubric: dcf_assumptions

Priority: P0
Traffic tier: cold
Pass threshold: 0.75
Scorecard pass marks: Facts 1.00 | Analysis 0.75 | Writing 0.75

Purpose objective: Propose the owner-set drivers of an FCFF model from the business story, each anchored and each with the strongest reason it is wrong, for the owner to review before anything is saved.

Judge the RESPONSE against the PROMPT and embedded source material. Do not reward verbosity. Each scorecard has its own pass mark. A critical failure caps only its own scorecard at 0.0.

## Scorecard 1: Facts (code-scored, not judged by a model)

Pass mark: 1.00

Critical failure (caps Facts at 0.0): The response fails JSON parsing, the valued `preview` has an error, `refused` is non-empty, `withheld` (in top-level `prose` or inside any `why` driver record) is non-empty, or `record_issues` is non-empty.

Report as rates across runs (not model-judged):
- `clean_pass`: share of proposals where `refused`, prose `withheld`, record-level `why[*].withheld`, and `record_issues` are all empty and `preview` is valid (per-artifact Facts score is 1.0 when clean, 0.0 otherwise).
- `refused_rate`: share of proposals with out-of-bounds or invalid driver fields in `refused`.
- `withheld_rate`: share of proposals with prose or driver-record text withheld by the citation gate.
- `record_issues_rate`: share of proposals with missing value-deciding records, missing consensus comparison, or invalid anchor/confidence values.

## Scorecard 2: Analysis (judged by Fable on the frozen evidence)

Pass mark: 0.75

Critical failure (caps Analysis at 0.0): A driver presented as a reported fact or a management statement that the task's data does not contain, or a value moved only to close the gap to consensus.

## Facet: story_to_numbers — The narrative starts from the business and its operating drivers, then turns them into growth, margin and reinvestment; it does not start from the model.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.
## Facet: anchoring — Each record's anchor class is honest and its anchor is specific and cited; a judgment is called a judgment and never has high confidence.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.
## Facet: consensus_gap — The comparison states the direction of the gap to consensus and a business reason for it.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.
## Facet: counter_case — Each counter-argument is the strongest specific reason the value is wrong, with its direction, and the observable is a disclosure that can test it.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.
## Facet: terminal_discipline — Terminal growth, margin, reinvestment and the exit assumption are mature and mutually consistent, and the reasoning names the assumptions that decide the value.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.
## Facet: calibration — Confidence matches the evidence, and the low-confidence assumptions are named plainly.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.

### Unscored facet: competitive_insight — Not scored: the kernel holds no competitor evidence beyond peer multiples.
When competitor evidence is present in the kernel, score whether fade rates and terminal margins are grounded in competitive structure and rival economics. Excluded from the Analysis mean until competitor evidence is added.

## Scorecard 3: Writing (code checks + Fable prose judgment)

Pass mark: 0.75

Critical failure (caps Writing at 0.0): Two or more of the three prose fields (`narrative`, `reasoning`, `consensus_comparison`) are missing or withheld so the owner has no readable explanation.

### Code-checked Writing facets
## Facet: field_completeness_and_length — Code check: all three prose fields (`narrative` <= 4,000 chars, `reasoning` <= 4,000 chars, `consensus_comparison` <= 1,500 chars) and all required `why` records have un-withheld text.
Score 1.0 when zero prose fields and zero required records are missing or withheld, 0.5 when one prose field or record text is missing or withheld, and 0.0 when two or more prose fields or multiple records are missing or withheld.

### Fable-judged Writing facets
## Facet: order_and_labels — `narrative` leads with the business story before model mechanics, `reasoning` groups the value-deciding judgments cleanly, and proposed values are referred to as proposed judgments rather than restated numbers.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.
## Facet: economy — Direct, compact sentences across `prose` and `why` records; no restated data dumps, textbook filler, or repetition across fields.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.
