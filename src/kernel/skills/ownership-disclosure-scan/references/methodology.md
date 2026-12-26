# Ownership-disclosure methodology

## Form 13F

Primary authority: SEC EDGAR submissions, filing documents, and official Form 13F
data. Resolve managers to CIKs and select filings by `reportCalendarOrQuarter`,
not merely by the latest filing dates. Search current submissions and referenced
submission-history files.

For each manager and period, enumerate `13F-HR`, `13F-HR/A`, `13F-NT`, and
relevant amendments. Read the cover page: a restatement replaces the effective
information table; an amendment that adds holdings supplements the effective
table. Apply multiple amendments in filing order while retaining every accession.
Confidential-treatment, notice, combination-report, or unclear-amendment coverage
makes the package partial unless the effective holdings can be reconstructed.

Reconcile information-table row count and total value to the filing Summary Page.
Check each filing's value units independently: some filers still report XML `value` in
thousands post-2023 (median implied share price `< $2` flags `×1,000` scaling). Require
exact `tableEntryTotal` match; warn (do not abort) on minor `tableValueTotal` rounding
drift. Aggregate split rows and diff current vs. prior effective packages using
`(cusip, putCall, sshPrnamtType)` (plus discretion/other-manager when needed). Use share
or principal quantity—not market value—to classify `new`, `add`, `trim`, `exit`, or
`unchanged`. Flag probable stock splits and unresolved security-identity changes as
`ambiguous`. Keep options distinct and label option values as underlying notional. Resolve
offshore letter-prefixed CUSIPs via `ID_CINS` alongside `ID_CUSIP`. Do not infer shorts,
net exposure, or an executed trade from long holdings snapshots.

### Consensus and divergence across managers

Managers hold the same name for different reasons. `style` in `watchlist.json` records the
mandate (for example `macro/tech`, `growth/tech`, `quality/growth`, `macro/event`); read every
move against it. Compare equity moves only, and keep two separate lists:

- **Consensus:** two or more managers moved, and all moved the same way (`new`/`add`, or
  `trim`/`exit`). Agreement between different styles is broader evidence than agreement
  within one style, where funds often share the same factor exposure.
- **Divergence (battleground):** at least one manager bought and at least one sold. Show both
  sides with person, firm, style, and move. Never net them into one score or herd signal.

Opposite moves can be consistent with each other. Consider, and label as inference:

- **Mandate and horizon:** a macro fund can cut a tactical position or hedge while a long-term
  compounder adds to the same business.
- **Trim vs. exit:** a trim after a rise can be risk management or a position limit; only a
  full `exit` is consistent with a dropped thesis, and it does not prove one.
- **Options vs. equity:** a put can hedge a long position, and a call can replace shares. Do not
  count either as equity conviction.
- **Timing:** both sides are quarter-end snapshots filed up to 45 days later. Either manager may
  have reversed since, and the trades may have been weeks apart at different prices.

A manager who appears on both sides of one ticker (a CUSIP change, two share lines) has no clear
direction and is left out of both lists. The lists cover the largest moves per bucket (`--top`),
so a name absent from them is unexamined, not agreed on; check it with `--ticker`.

Report each package's report period, filed date, accession, form, official URL,
amendment disposition, reconciliation result, and ticker-mapping coverage by row
count and reported value. Call out the usual reporting lag and securities omitted
from 13F coverage.

Official references:

- SEC Form 13F FAQ: https://www.sec.gov/rules-regulations/staff-guidance/division-investment-management-frequently-asked-questions/frequently-asked-questions-about-form-13f
- SEC Form 13F data sets: https://www.sec.gov/data-research/sec-markets-data/form-13f-data-sets
- SEC filing technical specifications: https://www.sec.gov/submit-filings/technical-specifications

## U.S. congressional Periodic Transaction Reports

Primary authorities are the House Clerk financial-disclosure portal and Senate
eFD public search. Record chamber, official report ID/version, filer, owner
(self/spouse/dependent when reported), filed date, transaction date, transaction
type, asset description, disclosed ticker or explicit mapping status, amount
range, page/row locator, and official URL.

Keep purchases, sales, and exchanges distinct. Preserve amount bands; never turn
them into exact dollars or midpoint estimates without labeling a separate
calculation. An ownership label does not prove who directed the transaction, and
a filing does not prove intent or an informational advantage.

Search and reconcile originals, corrections, and amendments. A correction may
supersede the effective view, but retain both versions; unclear replacement
semantics remain unresolved. Report House and Senate acquisition completeness
separately, including query scope, result/page counts, fetched documents, parsed
documents, and failures. For House Clerk electronic PTR PDFs (`200xxxxx`), strip
`\x00` NUL bytes emitted by small-caps fonts; flag image-only scans (`< 50` chars,
typical of 7-digit `822xxxx` DocIDs) as `scanned_not_read` (`partial`) with their
direct PDF URL. Scan both current and prior year ZIPs across year boundaries.
Senate eFD enforces a statutory prohibition-agreement POST form and Akamai Bot
Manager cookies that block backend HTTP pulls; use visible browser inspection for
Senate queries (never bypassing CAPTCHAs or anti-bot checks), or report
`Senate not checked`. Portal agreement, CAPTCHA, availability, or parse failure
means `partial` or `unknown`, never zero activity.

Periodic reports can arrive after the transaction. A filing-window scan must show
transaction dates separately; a transaction-window scan needs enough forward
filing buffer to cover the statutory reporting window. Senate public online scope
does not establish staff-level completeness.

Official references:

- House financial disclosures: https://disclosures-clerk.house.gov/FinancialDisclosure
- House Periodic Transaction Report calculator: https://ethics.house.gov/periodic-transaction-report-calculator/
- Senate financial disclosures: https://www.ethics.senate.gov/public/index.cfm/financialdisclosure
- Senate eFD search: https://efdsearch.senate.gov/search/home/

## Coverage receipt

For every target or chamber, emit:

```text
target · requested period/window · official queries/pages · results enumerated
documents fetched/parsed · amendment disposition · reconciliation/mapping status
coverage = complete|partial|unknown|failed · gaps
```

Aggregate coverage is never stronger than its weakest in-scope component. A
complete zero-result receipt is a finding; an incomplete search is a gap.
