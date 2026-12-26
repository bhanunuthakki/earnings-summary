# DCF ⇄ Google Sheets round trip

Push an issuer's latest kernel DCF workbook to a Google Sheet so the owner can edit the
yellow cells of `Model` and `Valuation` in the browser, then pull the edits back as a new
dated DCF run. `dcf_valuation.md` owns the method, the five tabs and the override policy.

The formulas of the Sheet show the effect of an edit at once. The stored value always comes
from Python: `pull` exports the Sheet as xlsx, reads the input cells, and saves a run
(`dcf.import_sheet`), exactly as a local workbook import does.

```
 push ─►  Google Sheet  ─► (owner edits yellow cells) ─►  pull ─► new DCF run
```

- Code: `src/kernel/dcf_sheets.py` (Drive client, push, pull), `src/kernel/dcf_workbook.py`
  (the five tabs) and `src/kernel/dcf_import.py` (the read-back and its stop rules).
- Reader: the DCF editor's Google Sheets push and pull buttons call the same functions.
- The credential-free path, `kernel dcf export --path <xlsx>` then `kernel dcf import
  --path <xlsx>`, needs **none** of the setup below.

## 1. Dependencies

Drive v3 and OAuth2 run over the Python standard library and `cryptography`
(`src/kernel/gdrive.py`), already in `src/kernel/requirements.txt` and its hashed lock.
No extra Google client packages are required.

## 2. Provide credentials

Credentials are **not** in the repo. Put a credential JSON at `gsheets_credentials.json` in
the app's secrets directory, or point `DCF_GSHEETS_CREDENTIALS` at it. The token is
`gsheets_token.json` beside it, or `DCF_GSHEETS_TOKEN`. Credentials are never printed,
logged or stored elsewhere; errors name the file path only. Two shapes are detected:

### Option A — User OAuth (recommended)

The Sheet is created in the owner's Google Drive. It costs a one-time browser consent.

1. In the Google Cloud console: create a project, **enable the Google Drive API**, and
   configure the OAuth consent screen (External; add the owner's account as a test user).
2. Create an **OAuth client ID** of type **Desktop app** and save its JSON (it looks like
   `{"installed": {...}}`) as the credential file.
3. Authorize once. This opens a browser and saves the token (mode 0600):

   ```bash
   python -m kernel dcf auth
   ```

   After this, push and pull (and the reader buttons) work without further prompts; the
   token refreshes itself.

### Option B — Service account (headless, no consent flow)

The Sheet is owned by the service account, so it must be shared with the owner.

1. Create a **service account**, **enable the Drive API**, and save its **JSON key**
   (`{"type": "service_account", ...}`) as the credential file. No `auth` step is needed.
2. On the first push, pass the account to share with. If the share fails, the Sheet is still
   recorded; run the same command again to share it:

   ```bash
   python -m kernel dcf push --db <db> --ticker <T> --share-with <owner account>
   ```

### Scope

Only `https://www.googleapis.com/auth/drive.file` is requested: per-file access to files
this tool creates. It cannot see Sheets or folders made by hand; always push first so the kernel
owns the file it later pulls. `link` and `--folder` work only with files this tool made.

## 3. Use it

```bash
# Push the latest DCF workbook (creates the Sheet on the first push, updates it after).
python -m kernel dcf push --db <db> --ticker <T>

# ...edit yellow cells in Model and Valuation, and write the reason in the notes cell...

# Pull the edited Sheet back as a new dated DCF run.
# --reason covers each edit whose row has no new note.
python -m kernel dcf pull --db <db> --ticker <T> --reason "<why>"
```

### All companies

```bash
# One row for each Portfolio and Evaluation company: tier, run, Sheet, state, review and grade.
# --check-drive also reads each Sheet, to find owner edits and Sheets in the trash.
python -m kernel dcf index --db <db> [--include-watchlist] [--check-drive] [--json]

# Bring all Sheets up to date. The first form only shows what it would do.
python -m kernel dcf push-all --db <db> --folder "Counterread DCFs" [--check-drive]
python -m kernel dcf push-all --db <db> --folder "Counterread DCFs" --apply

# Make an existing Sheet the company's Sheet. A preview until --save, which looks in Drive first.
python -m kernel dcf link --db <db> --ticker <T> --sheet-id <ID or address> [--save]

# Set the kind of model a company needs (dcf_valuation.md, section G). A preview until --save.
python -m kernel dcf set-tier --db <db> --ticker <T> --tier <tier_a|tier_b|none|default> \
  --reason "<why>" [--save]
```

- **Folder.** `--folder` (also on `push`) takes a folder name, ID or address. Without it, the
  kernel reads `DCF_GSHEETS_FOLDER`, and then `dcf_sheets.json` beside the database:
  `{"folder": "<name, ID or address>"}`. The dashboard runs as another Windows account and does not
  see the owner's environment, so the host uses the file. It holds no secret. A name with no folder yet makes one. Only a **new** Sheet goes into
  the folder; an existing Sheet stays where it is, and the owner can move it in Drive.
- **States** of a Sheet: `in_sync`, `sheet_behind`, `owner_edited`, `unlinked` (a model and no
  Sheet), `trashed` (in the trash, deleted, or not visible to this tool), `no_model`, and `unknown`
  (Drive could not be read). Without `--check-drive` the state comes from the stored records only,
  so it cannot show `trashed` or a new edit.
- **`push-all` skips** a company whose tier is `none`, one with no model, a Sheet that is
  `in_sync`, `owner_edited` or `trashed`, and a workbook that `kernel dcf check` blocks.
  `--portfolio-only` leaves out Evaluation. One failure does not stop the others; the exit code is
  then 1.
- **A linked Sheet** that the kernel never pushed counts as `owner_edited`: a push does not replace
  it without `--overwrite`.

Each push and pull is a `runs` row (job `dcf_sheet:<T>`) with the Sheet id and Drive's
`modifiedTime`. A push also stores the workbook's cell map and layout version, and it sends no
workbook that has a blocking finding in `kernel dcf check`. The kernel uses its own Sheet per company, never a Sheet id from the
thesis file.

## Caveats

- **A push refuses when the Sheet is `trashed`.** Restore it in Drive or link another one.
  `--overwrite` makes a new Sheet instead.
- **A push refuses when the Sheet changed after the last push or pull** (the owner edited
  it). Pull those edits first, or pass `--overwrite`; Google's version history keeps every
  state.
- **Edit yellow cells only.** A yellow cell is an input. A year between two yellow anchor
  years can be typed over: that year is then a stated point. A blue market or balance cell
  is an input too.
- **Rows can move, labels cannot change.** The kernel finds each input by its section, lever
  heading, case and year, so an inserted row is safe.
- **Each edit needs a reason**: the notes cell of its row, or `--reason`. The run stores the
  old and the new number, the date and the reason in `source.overrides`.
- An edit joins the **latest** run. A price or a rebuild stored after the push stays.

## Stop rules

A pull that finds one of these saves nothing and names the cell:

- a label or a column heading is missing, moved or there twice;
- an input cell is empty, holds words, or holds a formula without a saved figure;
- a number is outside the range of its lever, or the case weights are negative or all zero;
- a number is typed over a result;
- an input that sets the rows of the workbook is changed (the number of forecast years, the
  first forecast year). Change it with `kernel dcf edit`, then push again;
- the ticker, the run or the layout version is not that of the last push;
- the bear, base or bull value of the Sheet is not what the kernel gives for the inputs it
  read. A formula was changed, or the Sheet was not recalculated;
- an edit has no reason.

The workbook of a `legacy_value` run shows a carried value and has no input to pull.
A workbook from before the five tabs has one `Inputs` tab. The kernel still reads it back
through that tab, without the rules above.
