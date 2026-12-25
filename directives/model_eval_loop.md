# Model evaluation and qualification

**Class:** canonical. This file owns task-quality evidence for each kernel LLM purpose,
economic eligibility of a cheaper candidate, and qualification. `llm_calls.md` owns live
dispatch and the model pin.

## Outcome

A purpose changes model only after a cheaper complete candidate clears the same task
contract as the incumbent. Outage, missing coverage, judge failure or ambiguous evidence
yields HOLD; it never qualifies a candidate or silently preserves a stale pass.

## Executable authority

- `src/kernel/modeleval.py` (`kernel eval capture | run | status`): the frozen case set,
  contestant runs, gate-first scoring, brand-blind pairwise judging and the
  recommendation.
- `src/kernel/skills/eval-judge/SKILL.md`: the judge rubric.
- `src/kernel/evals/`: versioned Ask questions, golden cases and rubrics.
- `runs` rows with job `model_eval`: append-only evidence and recommendation history.

The kernel never switches its own model. A ready candidate is reported by
`kernel eval status`; the owner changes the pin in `llm.py`.

## Quality evidence

Each retained purpose has:

- one stable purpose name and a writer prompt the eval rebuilds exactly;
- typed input and output boundaries;
- representative cases taken from saved artifacts, including empty and failure inputs;
- deterministic checks: the `artifact.save` gate and the purpose's business invariants;
  and
- per-call latency, cost, model, transport and failure records.

A single score is not evidence of a change until its noise is known. Report the interval
of each rate. Do not act on a difference smaller than that noise. Malformed output,
missing evidence, unavailable judges or incomplete coverage yields HOLD, never a silent
pass.

## Economic eligibility

Use the lowest total-cost complete runtime configuration that clears the quality gates,
stays within reliability and latency bounds, and keeps a safe failure path. Cheapest never
means the cheapest model name, token price or provider alone. Compare input, output and
retry charges, failure rate, tail latency, and subscription quota taken from protected
work. Use charged cost when it is known; otherwise label the estimate. Unknown cost is
unknown, never zero.

A benchmark score, provider reputation, family label or lower list price is not
qualification. The dated shared model-frontier reference may nominate candidates; it
cannot qualify them.

## Evaluation sequence

1. Freeze the case set, prompts, incumbent and candidate configurations, and rubric.
2. Run both contestants on identical inputs with the gate-driven revisions production gives:
   up to two for a readout (`loop.REVISIONS`), one for every other purpose.
3. Apply the gate first. A refused body is a deterministic loss, judged by no model. A
   transport failure is an error, not a loss.
4. Show pairs that both pass to the judge brand-blind, twice, in both orders.
5. Store attempted counts, error rates, agreement, parity, latency, cost and evidence
   versions.
6. Produce exactly one recommendation per purpose and candidate: `SWITCH_DOWN`,
   `KEEP_INCUMBENT` or `HOLD`.

No completed cases, excessive candidate or judge errors, incomplete coverage or
conflicting evidence is HOLD. Never convert infrastructure failure into a quality result.

## Qualification

`kernel eval status` marks a candidate ready after three `SWITCH_DOWN` verdicts in a row
(no-evidence HOLDs are neutral) whose pooled parity has a 95% Wilson lower bound of at
least 0.70. HOLD never switches or reverts production. A prose edit, eval run or judge
cannot change production routing; the pin change is an owner action and Git keeps its
history.

## Stage calibration

- Exploration: a small smoke comparison may nominate a candidate but cannot qualify it.
- Recurring personal use: representative cases, deterministic failures, retained pairwise
  evidence, cost and latency data, and tested failure behavior are required.

Increase sample and judge breadth when observed error, decision consequence or
uncertainty warrants it, not because a provider is new.

## Verification

For a change to this loop, run the focused `modeleval` tests. A live eval is additional
evidence, not a substitute for deterministic proof; if it is unavailable, report that.
