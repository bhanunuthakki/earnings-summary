# LLM call boundary

**Class:** canonical. This file owns live call entry, the model pin, transport behavior,
call records and the financial narrative gate. It does not qualify candidate quality or
promote cheaper models; `model_eval_loop.md` owns those decisions.

## Outcome

Every kernel LLM call crosses one module, names a purpose, leaves an attributable call
record, and fails in a way the caller can tell apart from a valid empty result.

## Executable authority

- `src/kernel/llm.py`: `complete` (the membership `claude -p` CLI), `gemini` (the
  metered eval candidate only), the model pin `MODEL`, the child environment, secret
  lookup and `record` (one `runs` row, job `llm_call`, per attempt).
- `src/kernel/artifacts.py`: `artifact.save`, the verification gate every generated
  artifact passes before it is stored or shown.
- `src/kernel/modeleval.py`: the eval procedure; see `model_eval_loop.md`.

Model IDs and prices are executable facts in `llm.py`. This directive never qualifies a
model by reputation or copies those values.

## Call contract

A new call names a stable purpose, defines typed inputs and outputs including valid empty and
failure states, and handles `LLMError` (its `reason` is a short class name such as `quota`,
`auth`, `timeout` or `bad_output`) without manufacturing a successful empty value. Call sites
do not add ad hoc retries, model IDs, fallback chains or open-ended response parsing. The rule
check keeps provider clients inside `llm.py`.

## Financial narrative grounding

This contract applies to all application LLM financial narratives: readouts, pre-earnings
briefs, research notes, lenses, Ask answers, red-team reviews and decision drafts. It also
applies when an agent assembles a standardized report without calling the application's
LLM. No service, model, transport, cache or template may lower this boundary silently.

### Before generation

Resolve the issuer, requested fiscal periods, knowledge cutoff, user scope and required
claim classes. Read the existing verified corpus through the kernel fact tools
(`facts.get`, `calc.*`, stored passages). Row presence, provider retrieval, confidence
and a source link do not establish admission. Keep the metric definition, source
document and locator, fiscal start and end and period type, currency, unit and scale,
scope, accounting basis, precision, and actual versus guidance, consensus or assumption
status in the model context. Derived values need their operands, compatible definitions
and reproducible calculation.

If the required corpus is insufficient, state the gap and continue with the supported
analysis; mark each missing value unavailable. Routine intake inside the coverage target
in `AGENTS.md` needs no new approval. Ask the owner first only for metered spend or for
collection beyond that target. Unattended work continues the same way and never invents
consent for metered spend.

Bounded research reduces the population to verify, not factual fidelity. Label the exact
reviewed window, source basis and gaps of an ad hoc assessment. Open-ended conceptual
research can proceed with visibly labeled hypotheses or assumptions. Company-specific
factual anchors still use verified facts; the open-ended label never licenses an invented
fact.

### Before release

Check every material factual assertion in the complete output against the selected
corpus, not only its cited URL or numerical tokens. Verify the metric, period, currency,
unit and scale, scope, accounting basis, comparison, qualifiers and actual or forecast
status. Replay calculations through their owning code. Model interpretation stays visibly
separate from reported facts and estimates.

`artifact.save` runs before any stored or shown artifact: every number sits in a sentence
with a cite token (`[f:]`, `[p:]`, `[t:]` or `[s:]`) and matches the cited object at the
shown precision. A refused body is not stored as current; the writer gets one revision.
Do not release a known contradiction with only a corrective footnote. Missing rows cannot
establish zero, no concentration, no risk, no change or complete extraction.

Prompt adherence, a citation, a schema-valid response or a warning footnote is not
verification. Representative negative cases include a correct number with the wrong
metric, denomination, period, scope or actual/forecast status; a conflicting value; a
stale or restated fact; an unsupported comparison; and absent evidence described as a
negative finding.

## Transport and spend

`src/kernel/llm.py` owns transport, fallback and the call record; `src/kernel/tests/test_llm.py`
proves them. Two decisions stay with the owner: metered fallback (`allow_api_key=True`) needs
the owner's yes for that one run, and each metered `gemini` eval run needs a spend cap the
owner approved (`gemini_backend.md`).

## Change workflow

- New purpose or material prompt change: add representative cases under
  `src/kernel/evals/` and run the purpose's tests and gate cases.
- Transport change: test the child environment, quota and auth classification, the
  per-run key opt-in, and the call record.
- Model switch: follow `model_eval_loop.md`; the owner changes `MODEL` in `llm.py`.

CI never substitutes a live model call for deterministic tests. Unavailable live eval
evidence is reported as unavailable or HOLD, not inferred from a green unit suite.
