# DCF ⇄ Google Sheets round trip

Push an issuer's latest kernel DCF workbook to a Google Sheet so the owner can edit the
Forecast inputs in the browser, then pull the edited Sheet back as a new dated DCF run.

The Sheet is **purely an input editor**. The recompute always happens in Python: `pull`
exports the Sheet as xlsx and imports its Inputs as a run (`dcf.import_sheet`), exactly as
a local workbook import does.

```
 push ─►  Google Sheet  ─► (owner edits Forecast inputs) ─►  pull ─► new DCF run
```

- Code: `src/kernel/dcf_sheets.py` (Drive client, push, pull) and `src/kernel/dcf.py`
  (`export_sheet`, `import_sheet`).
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
2. On the first push, pass the account to share with:

   ```bash
   python -m kernel dcf push --db <db> --ticker <T> --share-with <owner account>
   ```

### Scope

Only `https://www.googleapis.com/auth/drive.file` is requested: per-file access to files
this tool creates. It cannot see Sheets made by hand; always push first so the kernel owns
the file it later pulls.

## 3. Use it

```bash
# Push the latest DCF workbook (creates the Sheet on the first push, updates it after).
python -m kernel dcf push --db <db> --ticker <T>

# ...edit the Forecast inputs in the browser...

# Pull the edited Sheet back as a new dated DCF run.
python -m kernel dcf pull --db <db> --ticker <T>
```

Each push and pull is a `runs` row (job `dcf_sheet:<T>`) with the Sheet id and Drive's
`modifiedTime`. The kernel uses its own Sheet per company, never a Sheet id from the
thesis file.

## Caveats

- **A push refuses when the Sheet changed after the last push or pull** (the owner edited
  it). Pull those edits first, or pass `--overwrite`; Google's version history keeps every
  state.
- **Edit the Forecast inputs, not the Valuation sheet.** Only input edits reach the
  recomputed fair value.
