# DCF valuation policy

This directive owns how the kernel values a company and what a DCF workbook must show. It
governs the engines (`src/kernel/dcf.py`, `src/kernel/dcf_drivers.py`,
`src/kernel/dcf_archetypes.py`, `src/kernel/dcf_terminal.py`), the workbook
(`src/kernel/dcf_workbook.py`), the gate (`src/kernel/dcf_check.py`), the readiness tests
(`src/kernel/dcf_readiness.py`), the assumption pass (`src/kernel/dcf_assume.py`, with the live
writer skill `src/kernel/skills/dcf/SKILL.md`) and the blind judge (`src/kernel/dcf_judge.py`).
[`dcf_gsheets_setup.md`](dcf_gsheets_setup.md) is the procedure for the Google Sheet.

A specification in `src/kernel/dcf_specs/` holds names, units, directions and links only. The
owner's values, debates and class reasons stay in the stored run. They never go into this
repository.

## A. From research to levers

1. Start with the debates in the latest readout. Each main debate has one named lever, or a line
   in "Not modeled".
2. Each lever has a unit, a bound, a direction, an evidence class and an observable that can prove
   it wrong.
3. Cross-check measures (remaining performance obligation, cohorts, customer counts) are blue on
   cream. They never feed value. Value levers are yellow.
4. Label an undisclosed lever as judgment. Rank all judgments by the change in value per share.
   Python makes the ranking.
5. State the largest judgment first. Say if growth, or margin and stock compensation leverage,
   carries the case. The ranking tests operating cost and stock compensation together as one group.
6. A judgment inside a support test (fade years, return on new capital, long-run growth) is a
   judgment too. Name it.

## B. Accounting and valuation

1. The income statement is GAAP first. Stock compensation is a real cost. Charge it once.
2. The non-GAAP bridge exists only to compare with guidance and consensus. Compare consensus
   earnings per share with non-GAAP earnings per share.
3. Funded debt includes commercial paper. Operating leases stay out when lease cost is in operating
   cost. Never count both. Commercial paper is on file at face value. A short-term debt line can
   hold the same paper net of its discount. Add the paper only when no short-term line is on file,
   or when that line is the current part of long-term debt alone.
4. Label each ratio as last twelve months or one quarter. Do not compare a seasonal quarter with an
   annual limit without a note.
5. Growth company: the exit multiple sets 100% of terminal value. Gordon growth is a reverse test
   only: it shows the implied growth, from the exact formula with return on new invested capital.
   Show the exit multiple against a 10-year fade range. Each test says `OK` or `REVIEW`. Implied
   growth above the Treasury yield is `REVIEW`.
6. Mature company: Gordon growth is primary. The exit multiple is the cross-check.
7. The class belongs to the company, not to a scenario. It is stored with a reason and an author.
8. Peers check the multiple. They never feed value. Select them by business model and scale. Do not
   mix sectors with different economics: application software has no cybersecurity peers.
9. Show an excluded but relevant peer beside the median, with the reason. A live formula shows if
   including it changes the conclusion.
10. Form the driver view first. Then compare it with consensus. A gap above the limit needs a
    business reason. Never move a lever only to close a gap.
11. Buybacks are not circular. They use a price path that starts at the market price, not at the
    model's own value. A parity test proves that a buyback creates no value by itself. Buybacks
    stop at half of today's share count. The cash they leave stays in the company.
12. Exit returns use the `paid_out` basis (`src/kernel/dcf_exit.py`): constant diluted shares,
    post-balance-date unlevered FCF plus after-tax opening net interest paid out each year,
    opening net cash at exit, and exact valuation-date `XIRR`. Year-5 (`exit_multiple_y5`, on
    an FCFF run or when listed in the spec) and Year-10 (`exit_multiple`) multiples are picked deliberately from market
    comps, current/historical multiples, and business prospects at each exit horizon.
    For `platform_fcfe`, the exit P/E (`exit_pe`, or `exit_pe_y5` for Year 5) is held constant
    across bear, base and bull. The scenario multiple lever moves terminal ROE instead.
13. A country risk premium is added in full to the cost of equity. It is an input cell of its own.
14. A company with heavy investment shows its return on new capital: the profit added over the
    forecast for each unit of operating capital added. Below the return on new capital that the
    terminal value assumes, the test says `REVIEW`. It never feeds value.

## C. Presentation standard

1. A workbook has five tabs, in this order: `How to Use`, `Color Code`, `Model`, `Valuation`,
   `Historicals`.
2. It has no charts, images, frozen panes, wrapped cells, merged cells, conditional formats,
   defined names, comments, hidden rows or hidden tabs.
3. The font is Arial. Each row has the same height. Google Sheets can round the height down.
4. `Color Code` names each fill and font colour in use. A typed number is blue. A formula is black.
   A link to another tab is green. An editable lever has a yellow fill. A forecast column is cream.
   A comparison of cases is soft green. A year that is part reported has an amber header.
5. Missing data is a grey `n/a`, never 0. A typed 0 has a source or a reason in its note.
6. Formulas use only the approved functions. There are no loops. A formula has no typed assumption;
   an assumption is an input cell. Links on the same tab have no tab name.
7. Text is complete and professional without any conversation. It has no chat text and no file,
   script or tool names.
8. Simulated percentiles and solved levers are rows of values from the kernel. The workbook has no
   random draws and no step-by-step solver.

Approved functions: `ABS`, `AND`, `AVERAGE`, `CHOOSE`, `IF`, `LEFT`, `MAX`, `MEDIAN`, `MIN`, `SUM`,
`SUMPRODUCT`, `TEXT`, `VALUE`.

## D. What each workbook shows

1. Multi-year consensus, its 90-day revision, and how fast it lets growth fade.
2. Curated peer multiples, and the company's own multiple against its history.
3. "Do not trust yet", data freshness, "Rests on judgment" with the largest first, and
   "Not modeled".
4. The change bridge from the earlier run, with sources and owner overrides. The steps add up to
   the change in value. Their order is fixed and changes the size of each step.
5. Each thesis limit that the bear or base case crosses, with the year and the value.

A model type that has no figure for one of these lines shows `n/a` with the reason. It never shows
an invented row.

## E. Readiness

The gate (`kernel dcf check`) gives two results. A **block** means that the file is wrong: do not
push it or use it. A **flag** means that the file is correct and the owner must know something.

- Data older than its limit, or missing, is a flag.
- A price or a Treasury yield that differs from the row it cites by more than the limit is a block.
  The cited yield is the one of the day the assumptions were set, so a later move of the market is
  not a fault: the age of the yield shows it. A rate that the owner set, for that one company or in
  the shared set the run uses, is a flag: it is a choice, not a fault.
- A case value that differs from the stored run is a block. The gate says if an earlier version of
  the engine made the run. `kernel dcf audit` and `kernel dcf reprice-all` name each such run as
  `engine_drift`; `kernel dcf refresh` values it again.
- A bear, base and bull value that do not rise in that order are a block for a model built from
  business drivers. For another model type they are a flag: its case steps can offset.
- A value further from the latest price than the review limit is `unreviewed`. Without a price it
  is `cannot_judge`. So is one whose latest price is in another currency, or is older than the
  limit: no gap to that price is shown. Time alone does not release a value: with such a price it
  stays `unreviewed` if it is past the review limit from the last price in its own currency, or from
  the price it was made with, and no sign-off holds. Each reader of the value states this. Return
  and risk totals leave out an `unreviewed` value.
- An owner sign-off is valid for one run. It ends when the distance from the price grows by more
  than the sign-off room.
- An owner override survives each refresh, rebuild and edit until the owner removes it. If new
  evidence disagrees, show the conflict and keep the owner's value.

## F. Promotion

A workbook is `cleared` only when all of these are true:

- The gate has no block.
- An independent judge found no defect that changes a decision (P0 or P1).
- Each scored dimension is 4.0 or more of 5. An average cannot hide a weak dimension.

The owner can accept a P1 with a reason. It then no longer counts as open, and the finding and the
reason stay visible. Nobody can accept a P0. A grade is valid for one workbook file. It stays valid
when only the price changes. It ends when a lever, a note or the structure changes.

Code decides the result from the findings and the scores. A failed or incomplete judgment is a
hold, never a pass. A hold does not hide the last completed grade: readers show it beside the hold,
as an earlier grade. `cleared` does not replace the owner's sign-off of an `unreviewed` value.
Company evidence and judged packets stay on the canonical host.

## G. Which company needs which model

The list of a company sets its tier (`src/kernel/dcf_tier.py`).

| List | Default tier | What the company needs |
|---|---|---|
| Portfolio | `tier_a` | A driver model: a specification in `dcf_specs/<T>.json`, with levers that the readouts test |
| Evaluation | `tier_b` | The standard five-tab workbook. No driver specification |
| Watchlist | `none` | No DCF until the company moves to Evaluation |

- A `tier_a` company without a specification is `tier_a_pending`. It keeps its standard
  workbook until the specification is written, and the reader and the index show the pending state.
- A company on more than one list takes the first of Portfolio, Evaluation and Watchlist.
- The owner can set another tier for one company, with a reason:
  `kernel dcf set-tier --db <db> --ticker <T> --tier <tier_a|tier_b|none|default> --reason "<why>"`.
  It is a preview until `--save`. Do not save one that the owner did not ask for.
- An override stays when the company moves to another list. It ends when the owner sets another
  tier or `default`. Each choice is a `dcf_tier_override:<T>` row in `runs`; the newest one counts.
- A tier never removes a stored model, and `none` does not hide one.
- A specification file is all that a company needs to leave `tier_a_pending`. A run of its driver
  model still needs values: the owner or the assumption pass gives them.

### The kinds of driver model

The `archetype` of a specification chooses one of five kinds. All five share one path from gross
profit to value, so section B holds for each. Engine code never names a company.

| Archetype | For a company that | Revenue comes from | Its own tests and lines |
|---|---|---|---|
| `acv` | sells yearly contracts | contract value less losses, plus expansion; an optional overlay product | deferred revenue |
| `capacity_capex` | runs two to four segments on one capital base | each segment's growth, or its units times price | depreciation as a cost, return on new capital |
| `take_rate` | keeps a share of the volume in one to three marketplaces | gross volume times take rate; an optional payments and credit business | credit losses, funding interest, the owners' cash in the credit book |
| `wafer` | makes chips for others | wafers times price, for each group of nodes | depreciation as a cost, return on new capital |
| `units_dtc` | sells a brand through one to three channels | each channel's growth, or its units times price | gross margin by channel, inventory days, return on new capital |

- Name a segment in the specification. A segment with `units` and `price` names is units times
  price. A foundry's segments always are.
- The opening revenue of the segments, of other revenue and of the overlay must add up to the
  reported total. The engine refuses a run that does not.
- In all kinds but `acv`, state the cost ratios and gross margin before depreciation. If the
  reported ratios include some, state that part in `depreciation_in_costs_pct`, or it counts twice.
- A payments and credit business is on when `overlay.enabled` is true. A larger credit book raises
  value only while its yield is more than its losses, its funding and its running costs.
- The debt that funds a credit book must not be in `total_debt_m`. The model charges its interest
  through `credit_funded_share` and `credit_funding_cost`, so the same debt would count twice. The
  gate flags a run whose debt is not the reported debt with that funding taken out.
- The owners' cash in a credit book is the part that others do not fund. A year takes the change in
  that part, so a lower `credit_funded_share` takes cash for the whole book. When part of the year
  is reported, state the cash the book has taken so far in `ytd:credit_cash_m`, below zero when it
  took cash. The engine refuses a run without it.
- Inventory days are days of the cost of goods sold before stock compensation and depreciation. The
  reported ratio uses the full cost. Work it out again on this basis; do not copy it.
- When a company does not disclose a split (wafers by node, for example), mark the lever
  `"disclosed": false`. Its values are judgment, and the workbook says so.
- Put what the model leaves out in `not_modeled`.

## H. Limits

The code owns these limits. `src/kernel/tests/test_dcf_check.py` tests that this table agrees.

| Constant | Value | Meaning |
|---|---|---|
| `dcf_readiness.FRESH_DAYS.price` | 5 | days: market price |
| `dcf_readiness.FRESH_DAYS.treasury` | 14 | days: Treasury yield |
| `dcf_readiness.FRESH_DAYS.near_consensus` | 30 | days: consensus for the first two years |
| `dcf_readiness.FRESH_DAYS.peers` | 30 | days: peer multiples |
| `dcf_readiness.FRESH_DAYS.reported_quarter` | 120 | days: end of the latest reported quarter |
| `dcf_readiness.FRESH_DAYS.long_consensus` | 90 | days: consensus for later years |
| `dcf_readiness.CONSENSUS_GAP` | 0.05 | gap to consensus that needs a business reason |
| `dcf_readiness.GUIDANCE_ROOM` | 0.01 | room beside company guidance |
| `dcf_readiness.MIN_PEERS` | 3 | usable multiples that a median needs |
| `dcf_terminal.GROWTH_ROOM` | 0.01 | implied growth over the Treasury yield that suggests a growth company |
| `dcf_terminal.RONIC` | 0.30 | return on new capital in the tests, when a run states none |
| `dcf_terminal.LONG_RUN_G` | 0.035 | growth at the end of a fade, when a run states none |
| `dcf_terminal.FADE_YEARS` | 10 | years of the fade, when a run states none |
| `dcf.REVIEW_GAP` | 0.60 | distance from the price that needs a sign-off |
| `dcf.SIGNOFF_ROOM` | 0.10 | growth of that distance that ends a sign-off |
| `dcf.PRICE_DAYS` | 14 | days: a price that a value can still be compared with |
| `dcf.DRIFT_ROOM` | 0.000001 | gap between a stored value and today's engine that counts as noise |
| `dcf_check.PRICE_ROOM` | 0.01 | gap between a price and its cited row that blocks |
| `dcf_check.RATE_ROOM_BPS` | 10 | basis points: gap between a Treasury yield and its cited row that blocks |
| `dcf_drivers.SHARE_FLOOR` | 0.50 | share of today's count at which buybacks stop |
| `dcf_check.ROW_HEIGHTS` | 19.5, 20 | points: lowest and highest row height |
