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

- Windows is the always-on host. The `es-dashboard` service owns loopback `127.0.0.1:7421` and
  serves the kernel reader (`kernel serve`) from the host's kernel checkout; the Portfolio Tracker
  API owns loopback `127.0.0.1:8000` on that same host (`kernel.host procs` shows the live
  owners).
- A Mac task that needs more production data than `kernel.host sql` returns restores a kernel
  backup to a new scratch path: `python -m kernel restore --from <backup .db> --db .tmp/<name>.db`. A
  restore writes a new database only. Delete the copy when the task ends. `../AGENTS.md` owns the
  checkout-local database ban.
- A Mac browser must open the exact private HTTPS origin printed by live `tailscale serve status`
  on Windows. Mac `127.0.0.1:7421`, a remembered Windows computer name, a raw Tailnet IP, or the
  DNS name from `tailscale status` is not a substitute.
- Expose only the reader through Tailscale Serve (`tailscale serve --bg http://127.0.0.1:7421`).
  Keep both backends loopback-only; do not expose port 8000 separately and never use Funnel. The
  reader has no login: any device the Tailnet policy lets reach the Serve origin can read and
  change the workspace, so scope access with Tailscale ACLs or grants.
- After a Windows or Tailscale rename, reset and reapply Serve (`tailscale serve reset`, then
  `tailscale serve --bg 7421`, then `tailscale serve status`), set
  `EARNINGS_SUMMARY_PRIVATE_BASE_URL` to the exact new HTTPS origin, restart `es-dashboard`, then
  prove Windows-local reader and tracker health and a Mac-to-Windows page load.
- A CRD or browser tab that is auto-reconnecting, including one stuck on Connecting, still owns
  the GUI session. Before handoff, close or navigate it away, verify that it does not reconnect,
  and explicitly transfer the database, scheduler, service, and browser resources that remain in
  scope.

## Release and recovery

Keep code identity separate from durable state. The kernel database, blobs, backups and owner
files live under `%COUNTERREAD_HOME%`, outside the checkout. A code release changes only the
checkout.

1. Check the host checkout first: its HEAD, tracked changes and untracked code. Preserve any local
   edit before replacement; never use `git clean`, a hard reset or a mirror over state or private
   files.
2. Release one reviewed commit on `main`: fast-forward the host checkout to it, then restart
   `es-dashboard`. A schema change runs `kernel migrate`, which backs up the database first and
   then applies the migrations in order.
3. Do not release across the 02:40 `counterread_backup` task, and finish before the next
   `counterread_loop` pass or let `IgnoreNew` skip it. Another session can restart the service;
   tell the owner before a long step.
4. Verify the running code and the service after the release (`kernel.host status`, `tasks` and
   `procs`), then `kernel doctor --backups <home>\backups\daily` (with its `--db` and `--since`). A genuine later scheduled run
   supplies recurrence proof.
5. On failure, restore the previous commit and restart the service. Database recovery uses
   `kernel restore` to a new path, checked against its manifest; never blindly replace live state
   or discard rows a newer schema needs.
