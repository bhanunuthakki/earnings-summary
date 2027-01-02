# Model policy

This directive owns the model rules that code cannot decide alone.
`src/kernel/llm.py` owns the pin and the transports, `src/kernel/modeleval.py` the eval and its
judge, and `src/kernel/schedule/registry.json` the scheduled times and protected windows.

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
- `droid_complete` in `src/kernel/llm.py` (`factory_cli`) runs in an empty working directory with
  `DROP_ENV` stripping provider keys (including `FACTORY_API_KEY`) and disables all allowed
  built-in and user MCP tools discovered dynamically via `--list-tools` (failing closed as
  `tools_unverified` if discovery fails, times out, or returns an unverified/empty tool schema)
  plus `--disable-builtin-skills`. It serves as secondary subscription fallback for both Gemini
  (`agy` -> `droid`) and text Claude calls (`claude -p` -> `droid`) when the primary CLI is
  unavailable or hits quota.
- Known gap: `agy_complete` in `src/kernel/llm.py` meets this rule only in part. It passes `--sandbox`
  (terminal restrictions) and `--print-timeout`, and runs in an empty directory with no provider
  keys. But `agy` 1.6.4 has no equivalent of `claude --tools ""`: its other tools, such as file
  reads, stay on, and only the prompt asks for none. `agy --settings` was tested and rejects
  `disallowedTools` (`unknown setting`), so it cannot deny them either. Hostile text could
  therefore make an `agy` call read files on its machine. Whether a Gemini `MODEL` is worth that
  risk is the owner's decision; this policy records the risk and does not forbid the model.
