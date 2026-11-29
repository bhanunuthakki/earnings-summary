# Agent host operations runbook

This runbook supplies mechanics under the production authority in `../AGENTS.md`; it does not
choose a live path or grant execution permission. It covers host writes only: release, service
repair, snapshot restoration, scheduled-task change, file copy to the host, and resource handoff.
Each needs the owner's approval for the exact action.

Read-only inspection does not need this runbook. `python -m kernel.host --help` lists the actions
(`status`, `tasks`, `sql`, `ls`, `read`, `procs`); do not hand-write `ssh` for them. The route
comes from `~/.config/earnings-summary/host.json`, which mirrors the private host registry. If
that file is missing or the route fails, report it; do not guess a host.

## Mac/Windows listener ownership

- Windows is the always-on host. `es-dashboard` owns loopback `127.0.0.1:7421`; the Portfolio Tracker API owns loopback `127.0.0.1:8000` on that same host (`kernel.host procs` shows the live owners).
- A Mac task that needs more production data than `kernel.host sql` returns uses an approved provenance-bearing snapshot: `python cron/restore_db.py --latest --to .tmp/portfolio_local.db`, then `EARNINGS_SUMMARY_DB_PATH=.tmp/portfolio_local.db`. `../AGENTS.md` owns the checkout-local database ban.
- A Mac browser must open the exact private HTTPS origin printed by live `tailscale serve status` on Windows. Mac `127.0.0.1:7421`, a remembered Windows computer name, a raw Tailnet IP, or the DNS name from `tailscale status` is not a substitute.
- Expose only the dashboard through Tailscale Serve. Keep both backends loopback-only; do not expose port 8000 separately and never use Funnel.
- After a Windows or Tailscale rename, run the documented Serve reset/reapply flow, set `COMMENTS_SERVER_CORS_WHITELIST` to that exact new HTTPS origin, restart `es-dashboard`, then prove Windows-local dashboard/tracker health and Mac-to-Windows dashboard hydration.
- A CRD or browser tab that is auto-reconnecting, including one stuck on Connecting, still owns the GUI session. Before handoff, close or navigate it away, verify that it does not reconnect, and explicitly transfer the database, scheduler, service, and browser resources that remain in scope.

## Clean release alignment and recovery

Keep code identity separate from durable state. A clean release checkout may supply
`upgrade_database.py --repo-root` and readiness `checkout_root`; scratch remains the
configured product-state root. `--runtime-root` must name the actual OS-resolved managed
runtime, and `--db-path` must remain the configured canonical database. A separate code
checkout does not make that database isolated.

1. Preserve and reconcile the existing runtime and source edits before replacement.
   Retain their real Git HEADs, tracked changes, deletions, untracked code, and exact file
   bytes in verified manifests/archives. Reconcile status-only paths as well as Git diff
   output. Review each hotfix against the release, recording whether it is included,
   superseded, or retained outside deployment. Preserve private data, workbooks, credentials,
   environment configuration, virtual environments, and approved state junctions in their
   existing authority; never publish them as release content.
2. Build and validate one reviewed release commit through the normal repository path.
   The clean source checkout and installed runtime must have that same actual commit,
   matching migration graphs, and clean relevant source status. For `operational`
   readiness, the guard requires the source checkout to match freshly fetched
   `origin/main` exactly; for `migration` readiness, an ancestor checkout is also
   permitted when `git diff` against freshly fetched `origin/main` touches no
   migration-critical paths (failing closed if the diff is unavailable). Verify all
   installed source bytes against the prepared release manifest, including removals and
   unexpected source files; changing HEAD/index metadata or copying a partial patch is
   not deployment proof.
3. Coordinate the sole writer and affected service/scheduler owners before changing runtime
   code. Preserve existing enabled states and operating holds. Account for watchdogs and
   recovery actions so they cannot restart mixed code or restore an old release pin during
   installation. Keep registered actions at the canonical runtime path. Use an explicit
   reviewed code-only installation plan with retained predecessor bytes; do not use
   `git clean`, a hard reset, or a filesystem mirror over state and private files.
4. Before production writes, run the relevant native Windows immutable-file, junction,
   writer-lock, migration, and bounded-processing tests on the actual release bytes and
   managed Python/verified SQLite runtime. Fixtures must use explicit disposable database,
   environment, and secrets roots with provider effects excluded. A skipped Windows-specific
   behavior is not proof. Verify the real runtime and source identities again after installation.
   The dashboard and background ingestion must use the application-owned managed Python
   environment, including reviewed dependency versions; a matching source commit alone is
   insufficient. Manual refresh selects the deployed code root separately from product state.
   Reconcile service interpreter changes with the exact approved-owner baseline and retain
   both prior service configuration and baseline for rollback. Do not update shared global
   Python packages to compensate for an application owner using the wrong environment.
5. Create and validate the database snapshot, manifest, and Phase-0 backup/restore receipt
   under the coordinated writer boundary. Use `create_sqlite_snapshot.py`,
   `backup_restore_readiness_receipt.py`, and the managed SQLite bootstrap with
   `upgrade_database.py --phase0-backup-restore-receipt`; do not bypass readiness with direct
   Alembic or isolated-database flags. For migration 0040, verify retained queue rows,
   history, indexes, and foreign-key integrity before the approved bounded processing batch.
   Inspect its durable receipt and replay before extending processing; do not infer source
   completeness or semantic admission from successful byte capture.
6. Restore only the intended application owners and prior scheduler enabled states, retaining
   existing holds. Verify actual running code, configured state routing, and loopback service
   ownership (`kernel.host status`, `tasks` and `procs`). A genuine subsequent scheduled run supplies recurrence proof. On failure,
   stop the changed work and restore the retained prior code and matching watchdog pins.
   Preserve appended evidence and immutable files. Database restoration must use the validated
   snapshot and account for intervening legitimate writes; never blindly replace live state
   or force a downgrade that would discard rows requiring the newer schema.


## Filing-XBRL configuration recovery

The qualified bridge uses a fresh `earnings-summary-xbrl-mpl-` directory in its
AppContainer temporary directory. A hard process stop can leave that directory.
Four matching entries block another allocation. This is a recovery hold, not a
permission to delete an existing profile or unrelated temporary files.

1. Resolve the configured installation and its invoking identity through the
   canonical service or operator configuration. Do not infer the service route
   from an SSH user's environment. The launcher requires LocalSystem or an
   administrative operator and uses one protected global mutex across sessions.
2. Stop only the affected task-owned invocation through its process owner. Prove
   that the launcher and every child Job stopped. A stopped root PID alone is
   insufficient. Preserve the failure receipt and original source operands.
3. Derive the V2 package SID and query `GetAppContainerFolderPath` under that same
   identity. Match the profile's user SID and the actual contained TEMP path from
   the qualification receipt. Do not substitute the host TEMP or a user home.
4. Inspect only matching configuration entries in that verified private TEMP.
   Reject reparse points and identity changes. Record each entry's path, owner,
   file identity and size. Directory names or age alone do not prove ownership.
5. Use a separately reviewed exact recovery plan. Retain unknown or unique data.
   When deletion ownership is unproved, a bounded same-profile quarantine may
   preserve the entries and remove them from the allocation prefix. It needs
   explicit entry identities, a maximum of four retained entries and a review
   disposition before another recovery. Do not create an unbounded quarantine.
6. Recheck profile and directory identities. Run one bounded synthetic smoke
   through the configured installation. Require its cleanup and exact source/ACL
   parity. Keep processing on hold if any proof is missing. Never delete V1 or
   reset an existing V2 profile as incidental recovery.

The source installation descriptor must name the canonical protected
`sandbox_state_root`. All approved V2 releases share it. A pending record blocks
another run, including after forced termination. Preserve that record and its
exact invocation evidence for separately reviewed recovery. Unknown stop status
also retains the current process's write fences and owner resources. Closing the
process does not authorize removing the durable hold. No alternate state root,
profile reset or implicit retry may bypass it.

Legacy executable mode retains `run_capped_process`; that runner alone does not
prove Windows descendant cleanup. It is not the approved replacement source path.
Direct unbounded launcher invocation is not an operational entrypoint.

## Abandoned filing-XBRL global mutex

An abandoned `Global\EarningsSummaryFilingXbrlLauncherV2` mutex causes a refusal.
Keep this behavior. The previous invocation can have incomplete ACL cleanup.
Hold its service and scheduler owners before recovery. Resolve the exact invoking
user, immutable roots and owned Job receipts. Stop only verified owned children.
Require zero active Job processes and close all remaining launcher handles.

Compare immutable bytes and full ACL populations with the retained baseline.
Remove only proven invocation-owned grants. Preserve V1 and every pre-existing
V2 profile. Unknown ownership, changed bytes, a missing baseline or another live
owner causes HOLD. Do not change the mutex owner, DACL or name to bypass the hold.
After exact restoration, require one bounded acquire/release and contention check
without an abandoned-state exception. Run configured byte preflight before one
supervised replay. Do not retry an unchanged failure.
