# Rubric: dcf_workbook

One stored DCF run, judged alone against this standard. `directives/dcf_valuation.md` owns the
policy behind it. The stored run, its cited rows, and the peer/market context it does not use
are the whole record.

Score each dimension from 1 to 5 in 0.5-point increments. 5 is the standard in full, 4 has a
minor weakness that changes no decision, and 3 or lower is the stated failure. Do not raise one
dimension because another is strong.

## Dimension: structure — Structure and hygiene
5: All hard rules of the gate pass, and the stored run and its assumption notes read well alone.
3 or lower: A hard rule fails, or a note needs context from outside the run to be understood.

## Dimension: calculation — Calculation integrity
5: An independent calculation from the inputs agrees with the outputs and Exit IRRs, with no
hidden constants or unit/FX errors.
3 or lower: A valuation output or Exit IRR cannot be reproduced from the stated inputs.

## Dimension: terminal_value — Terminal value discipline
5: The method is correct for the company class. The implied long-run growth, the fade range, and
their own assumptions are visible.
3 or lower: The support test depends on a judgment that the run does not state.

## Dimension: citations — Citations and data accuracy
5: Each cite resolves and its stored row supports the claim: metric, period, unit, and basis.
3 or lower: A cited value, period, unit, or basis is wrong.

## Dimension: peers — Peer evidence quality
5: The peers fit by business model and scale. Omissions are named and tested.
3 or lower: A relevant peer is missing without a note.

## Dimension: calibration — Growth and multiple calibration
5: Growth fades smoothly. The exits fit growth, margins, and history. Gaps to guidance and to
consensus have business reasons.
3 or lower: The case needs a jump that the run does not explain.

## Dimension: honesty — Honesty and readout alignment
5: The largest judgment leads. Thesis breaks and open questions are plain. The assumption notes
agree with the model inputs and outputs.
3 or lower: The main driver of value is not disclosed.

## Dimension: returns — Exit returns and lifecycle multiples
5: Year-5 and Year-10 exit multiples are grounded in market comps, current multiples, and the
business's expected growth, margins, and competitive state at each exit horizon. Exit IRR,
exit multiples, and intrinsic value tell one consistent story.
3 or lower: An exit multiple has no link to comps or business prospects at that horizon, or the
return contradicts the valuation.

## Dimension: historicals — Historical record and definitions
5: Every figure shows its epistemic tier, period basis, and definition. Tie-outs hold, accounting
breaks are visible rather than smoothed, and missing figures state why. (Scored only when the
run includes a `history` block.)
3 or lower: Two definitions share a row, growth crosses a break, or an estimate reads as reported.

## Severity of a finding

- **P0**: a value, sign, unit, currency, method, or source is wrong, or the run cannot calculate.
  Examples: stock compensation is charged twice; a peer multiple feeds intrinsic value; cash is
  counted twice in an exit return.
- **P1**: the value is correct, but a reasonable owner could decide wrongly. Examples: the largest
  driver of value is not disclosed; a relevant peer is missing; a note contradicts the model.
- **P2**: a quality or presentation issue that affects no decision. Example: minor wording drift
  or non-material formatting note.

## Promotion

Code decides the result. A judge gives scores and findings only.

- `cleared`: the gate has no block, the judge is cross-family, no P0 and no open P1 is found,
  each scored dimension is 4.0 or more, and every cite resolves.
- `not_cleared`: one of these is not true (runs with gate blocks fail fast before the judge LLM
  is called).
- `review_note`: a same-family override review (`allow_same_family=True` or same-family fallback);
  never replaces an independent `cleared` grade and cannot have P1 findings accepted.
- `hold`: the call failed, the reply was not valid after one retry, or the packet was not blind
  or complete. A hold is never a pass.

The owner can accept a P1 with a reason. The finding and the reason stay visible. Nobody can
accept a P0. `cleared` does not replace the owner's sign-off. One call has noise: a change of 0.5
is not an improvement without repeats.
