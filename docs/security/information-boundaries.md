# Personal-use information boundaries

The application trusts the owner's devices and private network. It does not require a separate application login. Keep the reader behind private Tailscale Serve, keep backends on loopback, and limit network access to trusted devices. Remote desktop, device accounts, and provider accounts are separate access boundaries.

## Public source

Git ignore rules prevent ordinary inclusion; they do not control access to files. Keep credentials, account records, private reports, and operational receipts out of public Git history. The pre-push gate checks every outgoing commit, including private material removed before the final commit. Its scanner is a guard against known patterns, not proof that all possible personal information is absent. Review the exact staged paths and content before publication.

## Backups and AI providers

The daily backup (`counterread_backup`) keeps a consistent copy of the kernel database and its blobs, the thesis files and the tax profile on the host. Its off-host copy is encrypted before upload to the owner's Google Drive. The kernel writes no workspace archive: the legacy job that mirrored the working tree to Google Drive without encryption was removed with the legacy code on 2026-12-01. An archive it wrote before then is not encrypted and can hold private notes and research files. The owner accepts Google Drive as a trusted private-data boundary. Do not delete old copies without preserving recovery coverage.

Hosted AI features receive the portfolio and research context required for their purposes. This can include holdings, weights, account/tax context, and owner notes. Provider accounts and retention settings are therefore part of the privacy boundary. Log redaction does not remove this intentional research context from model requests.

## Reports

Readouts, memos and lenses are pages of the private reader, not standalone files. The
kernel has no offline export. A copy shared outside the owner's devices is a manual
publication: review the visible analysis for sensitive notes or financial information
first.

## Device protection

Malicious software running with the owner's permissions can read private files. Installed service code and its interpreter must not be writable by restricted sandbox accounts. Protect disks with encryption and keep recovery keys outside the affected device. Preparing a recovery key does not mean encryption is enabled. Never put a recovery key in Git, logs, or chat.
