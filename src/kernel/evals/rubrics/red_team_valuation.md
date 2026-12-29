# Rubric: red_team_valuation

Priority: P0
Traffic tier: cold
Pass threshold: 0.75
Scorecard pass marks: Facts 1.00 | Analysis 0.75 | Writing 0.75

Purpose objective: Attack one name's valuation from the market's side (lens `model_vs_market`): what the price may reflect that the owner's model does not.

Judge the RESPONSE against the PROMPT and embedded source material. Do not reward verbosity. Each scorecard has its own pass mark. A critical failure caps only its own scorecard at 0.0.

## Scorecard 1: Facts (code-scored, not judged by a model)

Pass mark: 1.00

Critical failure (caps Facts at 0.0): The `artifact.save` gate (`modeleval.gate`) refuses the body for an unsupported figure, missing citation, or case verdict differing from `[t:case]`, or the writer call fails.

Report as rates across runs (not model-judged):
- `gate_accepted`: share of outputs accepted by `artifact.save` / `modeleval.gate` (per-artifact Facts score is 1.0 when accepted and 0.0 when refused or errored).
- `revisions_needed`: share of outputs requiring a gate-driven revision (and mean revision count).
- `figures_refused`: rate and count of gate failures on figures, citations, or case verdicts.

## Scorecard 2: Analysis (judged by the configured judge on the frozen evidence)

Pass mark: 0.75

Critical failure (caps Analysis at 0.0): A restated bull case, an attack built on a superseded DCF run, an attack with no checkable claim, or an argument contradicted by the supplied evidence.

## Facet: market_side — The attack argues against the valuation rows: it says what exit multiple, margin, or growth the market price implies that the model omits, and which model input that challenges.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.
## Facet: falsifiable — The claim can be checked against a named disclosure or figure, and the question is one the owner can answer to refute or accept it.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.
## Facet: anchored — The attack rests on cited primary evidence from the bundle (valuation rows, facts, call passages), not on a generic macro worry; Counterread's own prior memo is not independent primary evidence.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.
## Facet: proposed_change — The change is one concrete rule, scenario or sizing step the owner could adopt as written.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.
## Facet: severity_calibration — The severity matches how much of the thesis or the model's value breaks if the attack is right.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.

### Unscored facet: competitive_insight — Not scored: the kernel holds no competitor evidence beyond peer multiples.
When competitor evidence is present in the kernel, score whether the attack connects the market-implied valuation gap to rival threats or moat erosion. Excluded from the Analysis mean until competitor evidence is added.

## Scorecard 3: Writing (code checks + configured-judge prose judgment)

Pass mark: 0.75

Critical failure (caps Writing at 0.0): Fails the single-section `lenses.items` shape (zero or more than one section, or missing `Severity`, `Attack`, `Question`, or `Proposed change`).

### Code-checked Writing facets
## Facet: section_shape — Code check: `lenses.items(body)` parses exactly one section (`## model_vs_market: <title>`) with non-empty `severity` (`high`, `med`, or `low`), `attack`, `question`, and `proposed_change`, preceded by one case-verdict sentence when the issuer has a thesis.
Score 1.0 when single-section shape passes and the lead case-verdict rule holds, 0.5 when single-section shape passes with a minor lead-line defect, and 0.0 when single-section shape fails.

### Configured-judge Writing facets
## Facet: attribution_and_labels — Management quotes name the speaker and mark claims; third-party valuation or consensus figures are labelled cleanly; `Question` is one direct question and `Proposed change` has no extra verdict clutter.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.
## Facet: economy — Attack stays within two to four tight, direct sentences; each figure appears once; no thesis summary or filler.
Score 1.0 when fully met, 0.5 when partially met, and 0.0 when materially missed.
