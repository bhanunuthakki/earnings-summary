# Rubric: dcf_workbook

Pass threshold: 0.85

One stored DCF run, judged alone on its economic logic. `directives/dcf_valuation.md` owns the
policy behind it. The stored run, its cited rows, and the peer/market context it does not use
are the whole record.

Code has already checked structure, arithmetic, cites, units, and historical definitions, and the
page that shows the run has its own rubric. Do not score either of them here. If the packet proves
that a value is wrong, report it as a finding.

Score each facet from 0.00 to 1.00 in 0.25 increments. 1.00 is the standard in full, 0.75 has a
minor weakness that changes no decision, 0.50 has a real weakness that an owner must know, 0.25 has
little support, and 0.00 is the stated failure. Do not raise one facet because another is strong.

## Facet: driver_and_operating_trajectory [weight: 0.40] — Load-bearing drivers and operating path
1.00: The run isolates the 2-3 variables that move intrinsic value. Unit economics, margins, and
capital intensity follow from business causality, competitive position, guidance, and consensus, and
each gap to guidance or consensus has a business reason. The largest judgment leads. For
CapEx-heavy or buildout businesses, the trajectory explicitly distinguishes stage-varying ROIC —
early construction-in-progress (CIP) deployment lag and market-formation phases versus mature
steady-state capital efficiency. Key uncertainties, accounting caveats, and the triggers that would
break the thesis are plain.
0.00: The main driver of value is not disclosed, or the path needs a jump that the run does not
explain.

## Facet: terminal_value_and_lifecycle_returns [weight: 0.30] — Terminal value and exit returns
1.00: The Year-5 and Year-10 exit multiples fit the growth, margins, return on new invested capital
(RONIC), and lifecycle state expected at each horizon, recognizing per-case and stage-varying ROIC
where early CIP buildout or market-formation phases depress Y1-Y5 returns before mature Y6-Y10
incremental ROIC supports steady-state RONIC. Gordon-growth cross-checks support them. Fair value,
exit IRRs, and the cost of equity (`Ke`) tell one consistent story.
0.00: An exit multiple has no link to the business at that horizon, or an exit return contradicts
the valuation without an explanation.

## Facet: scenario_asymmetry_and_risk_calibration [weight: 0.20] — Real scenarios and honest odds
1.00: Bear and Bull are different operating outcomes with named mechanisms: a true break of the
thesis and real upside optionality. The probability weights are realistic and have a reason.
0.00: Bear and Bull only shift the Base inputs by a percentage, or the weights hide the downside.

## Facet: peer_and_market_triangulation [weight: 0.10] — Peers and market evidence
1.00: The peers fit by business model, growth, margin, and scale. The run tests its multiples
against the company's own history, and it states each material peer omission and why.
0.00: The peers do not fit, or a relevant peer is missing without a note.

## Severity of a finding

- **P0**: a value, sign, unit, currency, method, or source is wrong, or the run cannot calculate.
  Examples: stock compensation is charged twice; a peer multiple feeds intrinsic value; cash is
  counted twice in an exit return.
- **P1**: the value is correct, but a reasonable owner could decide wrongly. Examples: the largest
  driver of value is not disclosed; a relevant peer is missing; a note contradicts the model.
- **P2**: a quality or presentation issue that affects no decision. Example: minor wording drift
  or non-material formatting note.

## Promotion

Code decides the result. A judge gives scores and findings only. The weighted score is the sum of
each facet score times its weight.

- `cleared`: the gate has no block and no unresolved escalation, the judge is cross-family, no P0
  and no open P1 is found, the weighted score is 0.85 or more, every facet is 0.50 or more, and
  every cite resolves.
- `not_cleared`: one of these is not true (runs with gate blocks or unresolved escalations fail
  fast before the judge LLM is called).
- `review_note`: a same-family override review (`allow_same_family=True` or same-family fallback);
  never replaces an independent `cleared` grade and cannot have P1 findings accepted.
- `hold`: the call failed, the reply was not valid after one retry, or the packet was not blind
  or complete. A hold is never a pass.

The owner can accept a P1 with a reason. The finding and the reason stay visible. Nobody can
accept a P0. `cleared` does not replace the owner's sign-off. One call has noise: a change of one
0.25 step in one facet is not an improvement without repeats.

A grade made before this rubric has 1-5 dimensions. It keeps the rule it was made with: each
dimension 4.0 or more.
