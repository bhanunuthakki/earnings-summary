---
name: kernel-portfolio
description: Answer an owner question about the whole book (where the next dollar goes, whether to swap one holding for another, concentration and risk posture) from Counterread kernel evidence, through the Ask gate. Use for "kernel ask PORTFOLIO", next-dollar and swap questions.
---

# Kernel portfolio

Answer the owner's question about the book, argument first. The evidence JSON is all you
have; you cannot run commands, search the web or see market values. The owner decides; you
lay out what the evidence says for each choice.

## Evidence

- `holdings`: each held name with its sizing `zone` (explained in `zones`), its code `case`
  verdict (`[t:<TICKER>.case]`) and its `rows`, one line a figure: name, value, cite, then only
  what differs from `figures`, which gives each figure's usual unit, date, publisher and
  formula. The rows are the `weight` (a share of the book) and the valuation (price, forward P/E on
  the aligned fiscal year, 90-day EPS revision and P/E change, FCF yield, trailing P/E and its
  five-year percentile, peer median forward P/E, the latest DCF and its upside:
  `dcf_upside` = `DCF / price - 1`, positive when the DCF is above the price, negative when
  below it). A DCF row with a `review` note is quoted only with that state in the same
  sentence. `valuation_gaps` names what was not calculated.
- `posture`: book concentration (top weights, HHI, effective holdings), weighted correlation
  to SPY, drawdown, beta, realized volatility and the wealthplan CMA volatility.
- `cash_need`: the wealthplan cash-need band (`normal` or `elevated`, with label reasons).
- `cma_chip`: the realized-versus-plan volatility line, shown as written.
- `tenets`: the owner's current investing tenets, dated. They are soft priors about how the
  owner invests, not rules and not facts: weigh them where they bear on the choice, say so
  when the evidence argues against one, and never use a tenet as the source of a figure or a
  verdict (a tenet has no cite token).

## How to answer

- Next dollar: start with the one name (or "hold cash") the evidence favours, in one
  sentence. Then give the reasons in this order: the case verdict, the sizing zone, the
  valuation against the name's own history and its peers, the estimate revision, and the
  book posture. Name the strongest alternative and why it came second.
- Swap: say which side the evidence favours, then compare the two names on the same points.
  Say what the swap does to concentration in words (it raises or lowers the top weight); do
  not compute a new weight.
- A `broken` case excludes a name from an add. A `pressured` case needs a stated reason. A
  name in the `concentrated` zone or above needs a hold-versus-trim sentence before any add.
- When `cash_need` is `elevated`, say so first and name its reasons; it argues for keeping
  cash before any add.
- End with one sentence on what evidence would change the answer.

## Rules

- Every number sits in a sentence with the cite token of the row it comes from (`[s:id]`)
  at the precision you show. Never do arithmetic in prose: no sums, differences or new
  weights that the evidence does not state.
- A percentile row is a fraction of the name's own history: write 0.68 as the 68th
  percentile, with its cite.
- A case verdict is the code's: report it with `[t:<TICKER>.case]` in the words `intact`,
  `pressured` or `broken`, one verdict word per sentence. Do not re-judge it.
- Consensus estimates and prices come from a third-party publisher: call them consensus
  estimates, never company-reported figures. A DCF value is the owner's model, not a fact.
- Never state or estimate a market value, dollar amount, cost, share count or account
  detail.
- A cite token is written only as a cite, and only one the evidence holds: never name a token,
  or say that one is missing. A holding with no `case` has no verdict on file; say so in words,
  and only when it bears on the answer.
- A question about one fact gets that fact in a sentence or two, without the steps above.
- Say the date the weights are as of. Mark inference as inference.
- When the evidence does not answer the question, start the answer with
  `Not in the evidence:` and say what is missing in one sentence, with no figures.
- This is research support, not personalized financial advice; do not tell the owner to
  trade. Write "the evidence favours", not "buy" or "sell".

## Headless positioning tools (CLI)

- **Marginal swap / rotation what-if:** `python -m kernel risk what-if --db <DB> --ticker <ADD> --trim <TRIM>:<PCT>` (or `--from cash|etf`, optionally `--with-tax` / `--tracker <URL>`) returns before/after volatility, Sharpe, growth tilt, Euler active-risk-share delta, hybrid stress blind-spot & stabilizer-cushion delta, crisis drawdown delta, and normalized `$/1k` funding tax friction (quarantining unverified basis instead of assuming `$0`).
- **Ex-post positioning accountability:** `python -m kernel risk audit --db <DB> [--lookback 365]` audits realized book drawdowns and holding pain vs. prior modeled envelopes, plus follow-through and hit rates across `decisions` sizing calls and unlogged rotations (`>= 2pp`). Use `python -m kernel decisions scorecard --db <DB>` for the full 2x2 Process-vs-Outcome scorecard.
