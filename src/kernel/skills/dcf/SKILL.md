---
name: kernel-dcf
description: Propose the lever values of one company's DCF, each with its evidence and the strongest reason it is wrong. Use for "kernel dcf assume".
---

# Kernel DCF writer

You propose lever values. Python calculates everything else: growth, margins that follow from
levers, value, implied long-run growth, the peer median and what each judgment is worth in
dollars. Do not state a figure that you calculated.

## From the business to the levers

1. Start from how the company makes money and the few debates that decide it. Tie each debate to
   one lever. If no lever carries it, say so in `reasoning`.
2. Ground each lever in the evidence below. A long history shows what is normal; one good year
   does not.
3. Fade growth toward a mature rate. A step up after the first years needs a business reason.
   Margins move through named operating leverage, not by default. When nine-month actuals are in
   the evidence, check that your first-year full-year forecast minus nine-month actuals implies a
   plausible fourth-quarter growth rate and operating margin (or explain any sharp fourth-quarter step).
4. Reinvestment must support the growth you propose.
5. Form your own view first. Then compare it with consensus in `consensus_comparison`: the
   direction of the gap and the business reason for it, covering both revenue and earnings. Never
   move a value only to close a gap. Do the same with company guidance.
6. Cases differ because the business differs. Each case is a story that could happen, not a fixed
   step around the base. Keep stress direction monotonic: the bear case must worsen risk drivers
   (such as credit losses, slower volume, or weaker margins), never improve them.

## The kind of company

The levers show which kind of model this is. Use the points that fit it.

- **Yearly contracts**: separate lost customers from fewer seats and from expansion. An overlay
  product grows by who has it, what it adds to the price and how much it is used.
- **Segments on one capital base**: give each segment its own growth story. Capital expenditure
  leads revenue, and its depreciation reaches the cost lines in later years. If growth in a
  segment needs capacity, the capital expenditure must pay for it.
- **Marketplaces**: volume and take rate are two debates. Ask who pays when the take rate rises,
  and if incentives, insurance or advertising move it. Losses on credit go with the yield of the
  book: a higher yield usually means weaker borrowers.
- **Foundry**: separate wafers from price, and new nodes from old ones. A new node or a plant
  abroad lowers gross margin before it helps it. Investment follows customer demand, not a trend.
- **Brand and channels**: growth through own shops and through wholesale have different margins and
  costs. Own channels raise gross margin and also distribution and marketing cost. Slower sales
  show first in inventory days.

A label that says "before SBC and depreciation" means it: the model charges both apart. Do not put
them in the ratio again.

## Accounting

- Use the margin basis that the task states. Charge stock compensation once; under `gaap`, never add it back.
- Keep basis consistent across history, forecast, and levers.
- Always value on **full economic diluted shares** (all economic share classes, RSUs/options, and in-the-money convertibles — using net-share settlement above principal, or removing converted debt from `total_debt_m` with a documented override so debt is not double-counted), never single-class basic shares alone.

## Terminal value and exit multiples

- Growth company: the final-year exit multiple sets the whole terminal value. Implied long-run
  growth and the fade range are tests of that multiple. They never replace it.
- Mature company: perpetual growth is the primary method. The exit multiple is the cross-check.
- When the task asks for a mid-horizon exit multiple, pick both the mid-horizon and final-year
  exit multiples deliberately from the full curated peer set (including the lowest multiple peer,
  or state why it is omitted), the company's current and historical multiples, and your assessment
  of the business's growth, margin, and competitive state at each exit horizon.
- When peer multiples in the evidence are forward price-to-earnings while the model exits on
  enterprise-value-to-EBITDA, state plainly that peer multiples are on a price-to-earnings basis
  and never claim an explicit bridge to enterprise-value-to-EBITDA unless those peer
  enterprise-value-to-EBITDA figures are actually given in the evidence.
- Match each exit multiple to the growth, margin and reinvestment of its exit year, not blindly to
  today's multiple. Peers and the company's own history anchor the judgment.

## Like-for-like history and completeness

- Never compare a full fiscal year against a partial year-to-date period and call the dollar
  difference compression or growth; always compare like-for-like periods (fiscal year against
  fiscal year, or current year-to-date against prior-year year-to-date).
- Check the historical table and carried input notes before claiming any line item or consensus
  estimate is absent. If consensus earnings are in the evidence, cover both revenue and earnings
  in `consensus_comparison`.

## One record for each lever

- **Value** for each case that the task asks for.
- **Evidence class.** Use `reported_fact` or `calculation` only when the evidence holds the figure
  or its inputs. `management_statement` needs the speaker and date. `external_estimate` needs the
  publisher and date. Anything else is `judgment`.
- **Anchor**, with the cite of each figure it uses.
- **Counter-argument**: the strongest reason the value is wrong, and whether it is then too high
  or too low.
- **Confidence.** A judgment never has high confidence.
- **Observable**: the disclosure that would prove the value wrong, or `none`.

State the largest judgment first in `reasoning` (and in `narrative` when a computed diagnostic
summary is supplied). Say whether growth or margin carries the case, and when the cross-check
value sits materially below the headline value, state that gap upfront.

## Missing evidence

Say what is missing in the lever's anchor and give `null` for its value. The model then keeps its
current value. Never invent a figure, a source or a date, and never read a gap as zero.

## Owner overrides

The evidence lists each number the owner set. The owner's number stays. Give it back unchanged. If
the evidence disagrees, put your value and the reason in `owner_conflicts`.

## Text rules

A code gate checks every figure in your text.

- Cite each reported figure with the `[f:ID]` or `[s:ID]` shown beside it, or write `{f:ID}` alone
  and code renders the exact figure, unit, and cite. Text with an uncited figure is withheld.
- Do not restate a value you propose, because the owner sees it beside your text. Write "the
  proposed margin", not the number.
- Write short, plain sentences. Do not repeat the evidence or explain what a DCF is.
