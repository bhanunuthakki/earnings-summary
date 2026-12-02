# Gemini eval-candidate runbook

**Class:** runbook. This file owns Gemini Developer API setup and failure diagnosis for
the monthly model eval's candidate. `llm_calls.md` owns live calls and transport;
`model_eval_loop.md` owns qualification. Nothing in this runbook authorizes a production
route.

## Executable authority

- `src/kernel/llm.py`: `gemini` (one REST `generateContent` call), `gemini_key`, the
  output limit, the thinking level and the cost estimate.
- `src/kernel/lens_cli.py`: `kernel eval run --candidate gemini-... --spend-cap <usd>`,
  the per-run spend cap.

## Setup

1. Create or rotate a Gemini Developer API key in the provider's console.
2. Store it as `GEMINI_API_KEY` in the app's external env file (`EARNINGS_SUMMARY_ENV_FILE`,
   else the secrets directory that `llm.py` names). Never pass or print it on a command
   line. The key is sent only in the `x-goog-api-key` header.
3. Run one small `kernel eval run` with a low `--spend-cap`. A valid result includes a real
   answer and a `runs` row with the call's cost; a configured key alone is not proof of
   access.

The candidate is metered. Each eval run needs the owner's spend approval and a cap.

## Gemini 4 prompting and runtime constraints

Cross-project Gemini 4 applicability lives in
`/Applications/agent-instructions/procedures/context-engineering.REFERENCE.md`. Key adapter
and prompt constraints for `gemini-4-neon`, `gemini-4-hydrogen`, `gemini-4-carbon`, and
`gemini-4-argon`:

- **Sampling and thinking controls:** Omit `temperature`, `top_p`, and `top_k` (out-of-range
  values return `400`). Tune depth with `thinking_level` (`low`, `medium`, `high` default,
  `xhigh` on Neon/Hydrogen; `low`, `medium` default, `high` on Carbon/Argon; `minimal` is
  rejected) rather than shrinking `max_output_tokens`. Keep `max_output_tokens` at the
  65,536 synchronous default (or ≥32,768); input, thinking, and output share one 1,048,576-token
  window, and thinking tokens are billed as output tokens. Use `background=True` +
  `max_output_tokens > 65,536` for long decode, and keep HTTP timeouts ≥15 minutes.
- **Caching and prompt order:** Explicit caching (`cachedContents` / `caches.create`) is
  unsupported on Gemini 4. Implicit caching runs automatically on prompts ≥4,096 tokens
  (95% cached-input discount on hits), so place static instructions and shared context at
  the prompt prefix and dynamic inputs at the end.
- **Tools and structured outputs:** Never prompt via system instructions for raw-text JSON
  tool calls when zero tools are declared (`MALFORMED_FUNCTION_CALL`); declare native tools
  or constrain JSON via `response_format`.
- **Deprecations and retirements:** `gemini-2.5-flash` is retired from active fallback
  and candidate selection in favor of `gemini-3.5-flash-lite` (retained in historical
  registries only for ledger and replay compatibility); `gemini-2.5-pro` auto-routes on
  2026-12-01, and `gemini-3.5-flash` and `gemini-3.7-flash` are deprecated.

## Failure policy

- Missing or rejected key (`auth`): a setup stop; rotate the key and rerun the smoke.
- Spend cap reached (`spend_cap`): counted as candidate errors; the run ends with HOLD
  evidence, never a pass.
- Timeout, quota, HTTP or empty answer: a typed failure carrying a reason code only, never
  response text.
- A forced candidate fails rather than silently switching contestants.
- Schema or quality failure is not a transport decision; the eval owner returns KEEP or
  HOLD.

## Verification

Run the focused `llm` and `modeleval` tests after changes. Live provider evidence is
additional and must be dated; inability to obtain it is reported, never converted into a
pass.
