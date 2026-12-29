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
  arithmetic in prose, except for an estimate of your own marked
  `[e:<kind>@<period>]` (see the citation rules). If a growth rate or margin you need is not a fact, say it is not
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
## Risk buffers and competitive position
## What is in the price
## Thesis check
## What to verify next quarter
```

- **Quarter in one line:** one crisp sentence stating what changed operationally this
  quarter, the two or three decisive cited figures, and whether it changes the investment
  case.
- **What changed:** write analytical prose — never open with a bulleted P&L line-item
  recap ("Reported facts: - Revenue was..."). Organize around the two or three load-bearing
  operating mechanisms that decide the business (customer acquisition, cohort monetization
  or retention, pricing and mix, underwriting or delivery, funding, SBC and cost
  structure). Weave cited figures (`[f:]`, `[p:]`) directly behind the operating driver
  each one proves, and separate durable operational signal from seasonality, currency
  translation and one-off items. Reference the multi-quarter trajectory and forward bar
  shown in the code-appended `## Drivers` table without repeating it row by row. When
  `accounting_breaks` is present in the evidence (admitted `basis:break` or
  `segment:break` records), state the break beside reported growth and never smooth over a
  definition, segment or accounting-basis change. Mark
  analyst interpretation with `Inference:`.
- **What management said:** intersect prepared remarks and release tables with
  earnings-call Q&A: surface analyst pushback, management concessions, metric scope
  shifts, smoothing, disappearing disclosures and implied H2 or full-year guidance
  deceleration or reinvestment tradeoffs. Mark claims as management's claims; a product
  effect management reports is not independent proof. When the evidence has `claims_due`
  (what management said earlier about this quarter), state each with its cite, the
  reported figure's cite and the outcome (`met`, `beat`, `missed`, below or above the
  guided range, or `cannot be judged`); do not re-judge it.
- **What changed in what they say:** only when the evidence has `disclosure_changes`.
  They are ranked (`rank` 1 matters most). Pick the one to three that bear on the thesis
  and say each in a plain sentence: what changed and why it matters for the case. Cite the
  `[p:]` or `[f:]` the item cites, and quote only words that cited passage holds. Do not
  restate a tone score, residual, count or percent: they are model judgments or code
  counts, not reported figures, and the gate refuses an uncited figure. A tone or
  non-answer item is a prompt to read the call, never proof of a result; a tone rise is a
  caution, not good news. Never list them all. With no `disclosure_changes`, or none that
  bears on the thesis, leave this heading out entirely.
- **Risk buffers and competitive position:** re-test the primary post-print stress buffers
  using cited balance-sheet, cash-flow, credit/allowance, dilution/SBC and competitive
  passages from the release or Q&A (for lenders: loss-allowance coverage, default marks,
  capital headroom and deposit or FX sensitivity; for software and platforms: net cash vs.
  debt, post-SBC cash conversion, retention floors and rival moves in the value chain).
  Say whether each buffer improved or narrowed rather than listing generic risks.
- **What is in the price:** cite the supplied `valuation` rows (`price`, `forward_pe`,
  `peer_median`, `fcf_yield`, `trailing_pe`, `price_to_sales`, `dcf`, `dcf_bull`,
  `dcf_bear`, `dcf_upside` and reverse-DCF `dcf_base_*` / `dcf_implied_*` levers, each with
  `[s:id]`; or state `valuation_gaps` once and reason from operating returns when
  unpriced). When `owner_dcf` is in the evidence, use its bear/base/bull values and WACC
  (`[s:id]`) to bound prospective multi-year return paths against a hurdle; never say "no DCF is
  available" when `owner_dcf` is present. `dcf_upside` = `DCF / price - 1`: positive means the DCF is above the price,
  negative below it. Write -20% as "the DCF value is 20% below the price", never as "the
  price is 20% above the DCF". A DCF row with a `review` note is quoted only with that
  state in the same sentence. State as `Inference:` what multi-year operating path the
  live price assumes, candidly flag the one or two lowest-confidence multi-year
  assumptions, and test both directions — where market optimism outruns evidence and where
  the price or fade model may lack imagination about long-run unit-economics compounding.
  Do not write a `## Valuation` heading or valuation table (code appends that section), and
  never compute unstored spreads or ratios in prose.
  Write in plain-spoken owner voice: explain the business driver behind each number, never echo
  raw slide labels or stack four or more cited figures into one dense sentence, and close with a
  clear verdict on what remains unproven.
- **Thesis check:** one sentence per break rule with its `[t:<rule_id>]`, the cited
  quarter values and exactly one verdict word: `met`, `on watch`, `broken` or `cannot be judged`
  (with the reason, in plain prose without raw snake_case rule IDs outside cite tokens).
  The gate refuses a sentence whose word differs from that verdict. A rule judged on both
  bases gets one sentence for each: the reported figure with `[t:<rule_id>]` and the
  figure excluding the disclosed items with `[t:<rule_id>@ex_items]`. Do not pick one
  basis. When `case` is present in the evidence, state the overall case verdict with
  `[t:case]` (and `[t:case@ex_items]` when present): `intact`, `pressured` or `broken`,
  with the reason. That sentence names its one case word only: write "no rule failed or is
  on watch", never "nothing is broken" (the gate reads every verdict word). When the case
  reason lists unported soft rules, the same sentence says "the remaining qualitative rules
  were not judged" (no count: a bare number needs a cite). When `case` is empty (every
  rule is `cannot_judge`), state plainly that no rule could be judged so no case verdict
  is assigned, and do not cite `[t:case]`. A forward-looking sentence may cite a threshold
  with "would" or "if" and no verdict word.
- **What to verify next quarter:** three to five concrete operational checks, each naming
  the source document, the operational metric and what would alter conviction. Anchor any
  numeric threshold to a cited thesis rule (`[t:<rule_id>]` in the same bullet) or cited
  management guidance or baseline (`[p:]`/`[f:]`); otherwise state a directional or
  qualitative trigger — never invent a numeric cutoff (estimates `[e:<kind>@<period>]`
  are not allowed outside forward lanes).

## Citation rules (the gate enforces them)

- **Prefer `{f:<id>}` tokens for stored facts:** write `Revenue reached {f:12}.` — code renders
  `$64.6 billion [f:12]` with exact value, currency, scale, and sign (add no number, unit, currency,
  or `[f:id]` beside it). Use manual numbers with `[p:<id>]` / `[s:<id>]` / `[t:<rule_id>]` only for
  passages, series, or rule thresholds, and put each cite in the same sentence before the full stop.
- Keep prose crisp and scannable (under 2,200 words, excluding code-appended tables): lead each
  paragraph with the operating claim, not a stacked list of figures.
- `[f:<id>]` cites a fact. `[p:<id>]` cites a transcript turn or a release page or
  table. `[s:<id>]` cites a dated market, consensus, multiple or DCF row. The number must
  match: a fact or series row at the precision you show (`$64.6 billion` matches
  64,601,000,000; `-53.7%` matches `-0.537`), or a number that appears in the cited
  passage. For a release table, the number must sit in one row, or the sentence must name
  the row label.
- Show figures at the precision of the source, or rounded. Write `26%` only if the
  fact is between 25.5% and 26.5%. Keep exact reported currency/unit (`CHF`, `EUR`,
  `DKK`, `USD`) and never write a unitless money figure.
- An `Inference:` paragraph still cites every number it uses.
- Never let a figure of one lane read as another, and name the lane in the sentence:
  1. **Historical actuals** (`[f:]`, `[p:]`): the past tense, exact at the precision shown.
  2. **Company guidance and consensus:** say whose it is ("management guided to", "consensus
     expects"). Neither is a result, and neither is yours.
  3. **Owner and analyst estimates:** the owner's model (`dcf` rows, "the owner's model
     assumes") or your own estimate. The code-appended `## Drivers` section sets the owner's DCF
     assumptions beside the actuals and guidance; do not write or repeat it.
     Name the owner's model before each of its figures: "the owner's model assumes 12% core
     growth". Never tell one as a result or guidance ("core revenue grew 12%, as the model
     assumed"): the gate checks the value only, so this is yours to get right.
- Your own estimate is the one exception to the rule that every number matches its cite,
  wherever that rule is stated. Open the sentence with `Estimate:` or `Scenario:`, state the
  baseline it starts from with its cite, and put `[e:<kind>@<period>]` straight after each figure
  you estimate. The kind is `estimate` or `scenario`; the period is the future one the figure is
  for:
  `Scenario: the 90-day NPL ratio was 7.3% [f:1201]; if it rose to 9.0% [e:scenario@FY2028], new
  losses would pass the allowance of $2.1 billion [f:1202].`
  - The token goes after the figure and its unit, before any other word or cite:
    `50 million [e:estimate@FY2028] customers`. One token after a range with a dash
    (`9.0%-10.5% [e:scenario@FY2028]`) marks both ends; otherwise mark each figure.
  - Write the period as a fiscal year, half or quarter that ends after the last reported quarter
    (`[e:estimate@FY2028]`, `[e:estimate@2028]`, `[e:scenario@H1-2027]`, `[e:scenario@Q4-2026]`), a
    year of the forecast from `Y1` to `Y10` (`[e:scenario@Y10]`), or the years after the forecast
    (`[e:estimate@terminal]`).
  - The gate refuses a bare `[e:estimate]` or `[e:scenario]` (`estimate_period_missing`), a period
    already reported (`estimate_of_ended_period`) and any other form, such as `TTM`, `LTM` or
    `FY28` (`estimate_period_invalid`). It does not read the period from your words, so the
    sentence and the token must name the same one.
  - Every figure without the token needs its own source, in this sentence too: the allowance
    above is a reported actual, so it has its cite.
  - Never mark an actual, guidance, consensus or a figure of the owner's model. The gate also
    refuses a marked figure with no cited baseline on its line (`estimate_without_baseline`).
  - Use one or two at most, under **What is in the price** or **Risk buffers**, and only where
    they test the case. A readout saved by hand with `kernel save` takes none.
- Years and quarter names (`2026`, `Q3`, `FY2026`) need no cite. Spell out small counts
  that are not data ("two quarters"). Write calendar dates in ISO format (`2026-12-28`, never
  "December 28, 2026"), never wrap figures or `[f:id]`/`[s:id]`/`[p:id]` cite tokens in
  backticks, and use `- ` bullets rather than numbered lists.

## Evidence limits to state

Say plainly once when there is no dated consensus or saved pre-call bar (then no beat or
miss claim) and when Q&A coverage is partial, then continue the analysis with what the
evidence supports.
