---
name: kernel-readout
description: Write a post-earnings readout for one issuer and quarter from Counterread kernel tools, and save it through the artifact.save gate. Use for "readout", "what changed in <TICKER> Q<n>", or a P2+ kernel readout.
---

# Kernel readout

Answer three questions for the owner, in this order: what changed in the company this
quarter, whether it changes the investment case, and what evidence supports that. Lead
with the argument. Keep evidence behind the claims it supports, not in a dump.

The writer prompt carries the owner's research bar in place of the next line; read that
file before you write.

Include: earnings-summary-investing/references/research-bar.md

## Authority

- Figures come only from `facts.get` or `calc.*` (`python -m kernel get` / `kernel calc`),
  or from a passage that states them. Never do
  arithmetic in prose. If a growth rate or margin you need is not a fact, say it is not
  available. Do not compute it.
- Management wording comes only from passages (`python -m kernel passages`): call turns,
  or press-release and letter pages.
  Quote short phrases. Name the speaker.
- Thesis, break rules and the bear case come from `micro_thesis/holdings/<TICKER>.json`.
- No web search for company-reported data. No new collection: if evidence is missing,
  say so and list it under "What to verify".

## Steps

0. **Acquire, if the quarter is not in the kernel yet.** Each command fetches one source,
   keeps its bytes by sha256 and extracts it (a repeat fetch of the same bytes is a no-op):
   - `python -m kernel acquire --db <db> --ticker <T> --period <end> --sec` (SEC XBRL facts)
   - `python -m kernel acquire --db <db> --ticker <T> --period <end> --url <issuer URL>
     --kind ir_transcript` (or `ir_press_release`, `ir_presentation`, ...)
   Use only issuer URLs (the IR site, its CDN, sec.gov). If a source is missing, say so;
   new sources outside the agreed scope need the owner's approval.
1. **Quarter identity.** Pick the period end (for example `2026-09-30`) and period type
   (`Q3`). Find the transcript document:
   `python -m kernel passages --db <db> --ticker <T> --q "<distinctive words>"`, then
   `python -m kernel passages --db <db> --document <id>` for every turn in order.
   Use the turns whose `current` is true.
2. **Facts.** Run `python -m kernel get --db <db> --ticker <T> --period <end> --metric ...`
   for:
   - the financial lines: `revenue`, `operating_income`, `net_income`,
     `free_cash_flow`, `capital_expenditure`
   - every `tier_1_kpis` and break-rule `kpi_name` in the thesis file, by label
   - the same metrics a year earlier and a quarter earlier, when the argument needs the
     comparison
   Growth, margins and free cash flow come from
   `python -m kernel calc --db <db> --ticker <T> --period <end> --period-type <Q3>
   --formula revenue_yoy@1 --formula operating_margin@1 ...`, which stores each result as a
   citable derived fact and prints its `[f:id]`.
   Read `agreement`. If it is `conflict`, say which source the resolver chose and that
   another admitted source differs. Read `basis` and `scope`. When they are `unknown`,
   do not call a figure GAAP or consolidated unless a passage says so.
3. **Thesis check.** Code judges every break rule: run
   `python -m kernel thesis --db <db> --ticker <T> --period <end>` (the loop puts the same
   verdicts in its evidence). Each rule has a status, a reason and the cited quarters:
   - `met`: the thesis line holds (the break condition held in none of its quarters)
   - `watch` (write "on watch"): some, not all, of a break rule's quarters breach (legacy
     WARN), or a soft rule fired in all its quarters. Soft rules never break the case.
   - `broken`: the break condition held in every one of the rule's consecutive quarters
   - `cannot_judge`: no reported figure fits, a quarter is missing, or a rounded figure
     sits on the threshold
   When a judged quarter's release discloses one-time items, the rule is judged twice:
   as reported (`[t:<rule_id>]`) and excluding the items (`[t:<rule_id>@ex_items]`).
   Report the status; do not re-judge it. If you think a verdict is wrong, keep it and
   say why under "What to verify next quarter".
4. **Write** the body (below), then run the gate:
   `python -m kernel save --db <db> --kind post_earnings_readout --ticker <T>
   --period <end> --body <file> --input-file micro_thesis/holdings/<T>.json --dry-run`
5. **Fix every failure** the gate lists, then run it again without `--dry-run`. Stop
   after two failed rounds and report the failures instead of loosening the text.

## Body

```
## Quarter in one line
## What changed
## What management said
## What changed in what they say
## Thesis check
## What to verify next quarter
```

- **Quarter in one line:** one sentence with the two or three figures that matter.
- **What changed:** reported facts first, each with its cite. Then a paragraph that
  starts with `Inference:` for your reading of them.
- **What management said:** causes, guidance and claims, attributed. Mark a claim as
  management's claim. A product effect that management reports is not independent proof.
  When the evidence has `claims_due` (what management said earlier about this quarter),
  state each with its cite, the reported figure's cite and the outcome (`met`,
  `beat`, `missed`, below or above the guided range, or `cannot be judged`); do not re-judge it.
- **What changed in what they say:** only when the evidence has `disclosure_changes`.
  They are ranked (`rank` 1 matters most). Pick the one to three that bear on the thesis
  and say each in a plain sentence: what changed and why it matters for the case. Cite the
  `[p:]` or `[f:]` the item cites, and quote only words that cited passage holds. Do not
  restate a tone score, residual, count or percent: they are model judgments or code
  counts, not reported figures, and the gate refuses an uncited figure. A tone or
  non-answer item is a prompt to read the call, never proof of a result; a tone rise is a
  caution, not good news. Never list them all. With no `disclosure_changes`, or none that
  bears on the thesis, leave this heading out entirely.
- **Thesis check:** one sentence per break rule with its `[t:<rule_id>]`, the cited
  quarter values and exactly one verdict word: `met`, `on watch`, `broken` or `cannot be judged`
  (with the reason). The gate refuses a sentence whose word differs from that
  verdict. A rule judged on both bases gets one sentence for each: the reported figure
  with `[t:<rule_id>]` and the figure excluding the disclosed items with
  `[t:<rule_id>@ex_items]`. Do not pick one basis. Then the overall case verdict,
  with `[t:case]` (and `[t:case@ex_items]` when present): `intact`, `pressured` or `broken`,
  with the reason. That sentence names its one case word only: write "no rule failed or
  is on watch", never "nothing is broken" (the gate reads every verdict word). When the case reason lists soft rules not ported, the same sentence
  says the soft rules were not judged (no count: a bare number needs a cite). A forward-looking sentence may cite a threshold with "would" or "if"
  and no verdict word.
- **What to verify next quarter:** for each item, the source document, the figure and
  the threshold that would change the verdict.

## Citation rules (the gate enforces them)

- Put the cite token in the same sentence as the figure, before the full stop:
  `Revenue was $64.6 billion [f:522657].`
  A cite in the next sentence does not count: a sentence with two figures needs a cite
  that supports both, or split it.
- `[f:<id>]` cites a fact. `[p:<id>]` cites a transcript turn or a release page or
  table. The number must match: a fact at the precision you show (`$64.6 billion`
  matches 64,601,000,000), or a number that appears in the cited passage. For a release
  table, the number must sit in one row, or the sentence must name the row label.
- Show figures at the precision of the source, or rounded. Write `26%` only if the
  fact is between 25.5% and 26.5%.
- An `Inference:` paragraph still cites every number it uses.
- Years and quarter names (`2026`, `Q3`, `FY2026`) need no cite. Spell out small counts
  that are not data ("two quarters").

## Evidence limits to state

Say plainly when there is no dated consensus or saved pre-call bar (then no beat or miss
claim) and when Q&A coverage is partial. From the cited `valuation` rows (`[s:id]`; or
state `valuation_gaps` when absent), state as `Inference:` what the current price assumes
and test it against the operating trend; do not write a `## Valuation` heading or valuation
table (code appends that section).
