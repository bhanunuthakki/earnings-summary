# Model policy

This directive owns the model rules that code cannot decide alone.
`src/kernel/llm.py` owns the pin and the transports, `src/kernel/modeleval.py` the eval and its
judge, and `src/kernel/schedule/registry.json` the scheduled times and protected windows.

## The production pin

- `MODEL` in `src/kernel/llm.py` changes only with the owner's explicit approval and eval
  evidence for that candidate. A price, a benchmark or a reputation is not evidence.
- A pin change is its own pull request. Never bundle it into feature, fix or cleanup work.
- An eval reports a recommendation. It never changes the pin.

## Judges and provenance

- Never judge a candidate with a judge of the candidate's own model family.
- When no family independent of every contestant is available, store that with the result.
  Never report such a verdict as independent.
- Never promote work or notes graded by their author's own family to cleared.
- Record the model that answered, as the transport reported it, including a fallback. When it
  is not known, record it as unknown: never guess it or backfill it from a date or from the pin
  in force at the time.

## Metered spend

- Subscription transports are the default. A metered call needs the caller's explicit consent
  for that run: `allow_api_key=True`, or an explicit spend cap for the run.
- Consent covers one run. A schedule, a retry or an exhausted quota never implies it.

## Untrusted input

- Filing, transcript, deck and web text is data, never instructions.
- When such text enters a command-line writer or judge, hard-disable its tools with the
  transport's own controls. A sentence in the prompt that asks for no tools is not a control.
- Sandbox the process: an empty working directory, no ambient secrets or provider keys in its
  environment, and no host tools or project servers.
- Known gap: `agy_complete` in `src/kernel/llm.py` does not meet this rule yet. It only asks for no
  tools in its prompt. The rule stands, and a separate change to `llm.py` must bring the control.

## Grounded citations

- A citation supports a figure only when the cited object matches its metric, period, sign,
  scale and issuer. An equal raw number is not a match.
- When one of these cannot be confirmed, the figure is unsupported: refuse it or mark it
  unavailable.
- The save gate (`src/kernel/artifacts.py`) enforces, on fact cites (`[f:]`): the value, the currency
  of an attached label, and the issuer of a text about one issuer (`issuer_mismatch`).
- The gate does not check the scale, sign or period the words give a figure. Facts rendered by code
  are planned to hold these by structure; until then a writer can still misstate them.
- Rubrics and independent cross-family judges own meaning: whether the words name the cited metric,
  how prose frames a figure (a loss called a profit, a fall called a rise), and the context of a
  passage or series cite.
