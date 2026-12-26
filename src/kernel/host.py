"""Read-only command-line tool for the canonical host: `python -m kernel.host <action>`.

It replaces hand-written `ssh` for the actions that agents repeat most. The route and
the host paths come from a private configuration file outside this repository
(`EARNINGS_SUMMARY_HOST_CONFIG`, default `~/.config/earnings-summary/host.json`).
Nothing here writes to the host. Deploys, task changes and file copies stay with
`directives/agent_host_operations.md` and need the owner's approval.

`check` is the owner's health check: it says in plain English what needs action, with one `Fix:`
line each, and exits 1 only when something does.

Configuration keys: `ssh_config`, `ssh_alias`, `python`, `db_path`, `checkouts`
(name to path), `log_dir`, `task_path`, `services`, `health` (name to loopback URL),
`ports`, `latch_path`.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple, cast

DEFAULT_CONFIG = Path("~/.config/earnings-summary/host.json")
REQUIRED = ("ssh_config", "ssh_alias", "python")
READ_ONLY_SQL = re.compile(r"^\s*(select|with|explain)\b", re.I)
PAYLOAD = Path(__file__).with_name("host_remote.py")
REGISTRY = Path(__file__).with_name("schedule") / "registry.json"
SERVICES = ["es-dashboard", "portfolio_tracker_api"]
FINE = ("ok", "saved", "reused", "extracted", "graded", "text_only")  # as the Trust page reads them
NEUTRAL = ("running", "skipped", "partial")  # not over, not due, or done in part
REPORTS = {  # a job that writes a run only when the fact check refuses its report: what it saves
    "readout": "post_earnings_readout",
    "pre_earnings_brief": "pre_earnings_brief",
}
CHECK_DAYS = 7
RUNNING, NEVER_RAN = 267009, 267011  # Task Scheduler's last-result codes
GRACE = dt.timedelta(hours=2)

Transport = Callable[[dict[str, Any], str], str]


class HostToolError(Exception):
    """A direct message for the operator."""


def load_config(path: Path | None = None) -> dict[str, Any]:
    chosen = (
        path or Path(os.environ.get("EARNINGS_SUMMARY_HOST_CONFIG") or DEFAULT_CONFIG).expanduser()
    )
    if not chosen.is_file():
        raise HostToolError(
            f"host configuration not found: {chosen}. Create it from the private host registry; "
            "do not guess a route."
        )
    try:
        loaded = json.loads(chosen.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise HostToolError(f"host configuration is not valid JSON: {chosen}: {exc}") from exc
    if not isinstance(loaded, dict):
        raise HostToolError(f"host configuration must be a JSON object: {chosen}")
    config = cast(dict[str, Any], loaded)
    missing = [key for key in REQUIRED if not config.get(key)]
    if missing:
        raise HostToolError(f"host configuration {chosen} lacks: {', '.join(missing)}")
    return config


def ssh_transport(config: dict[str, Any], script: str) -> str:
    """Run `script` under the configured host Python. The script goes over stdin."""
    command = [
        "ssh",
        "-F",
        str(Path(str(config["ssh_config"])).expanduser()),
        str(config["ssh_alias"]),
        f"{config['python']} -I -",
    ]
    try:
        done = subprocess.run(
            command, input=script.encode("utf-8"), capture_output=True, timeout=180, check=False
        )
    except subprocess.TimeoutExpired as exc:
        raise HostToolError("host did not answer in 180 seconds") from exc
    if done.returncode != 0:
        lines = [
            line
            for line in done.stderr.decode("utf-8", errors="replace").splitlines()
            if line.strip() and not line.startswith("**")
        ]
        raise HostToolError(f"ssh failed (exit {done.returncode}): {' | '.join(lines[-3:])[:400]}")
    return done.stdout.decode("utf-8", errors="replace")


def call(
    config: dict[str, Any], request: dict[str, Any], transport: Transport = ssh_transport
) -> dict[str, Any]:
    script = (
        PAYLOAD.read_text(encoding="utf-8")
        + f"\nmain(json.loads({json.dumps(json.dumps(request))}))\n"
    )
    lines = [line for line in transport(config, script).splitlines() if line.strip()]
    try:
        loaded = json.loads(lines[-1])
    except (IndexError, json.JSONDecodeError) as exc:
        raise HostToolError("host sent no JSON reply") from exc
    if not isinstance(loaded, dict):
        raise HostToolError("host sent no JSON reply")
    reply = cast(dict[str, Any], loaded)
    if not reply.get("ok"):
        raise HostToolError(str(reply.get("error") or "host reported a failure"))
    return reply


def _need(config: dict[str, Any], key: str) -> Any:
    if not config.get(key):
        raise HostToolError(f"host configuration lacks `{key}`, which this action needs")
    return config[key]


def _host_path(config: dict[str, Any], path: str) -> str:
    """`name:rest` resolves against a configured checkout or `logs:`; other paths pass."""
    name, sep, rest = path.partition(":")
    roots = {**cast(dict[str, str], config.get("checkouts") or {})}
    if config.get("log_dir"):
        roots["logs"] = str(config["log_dir"])
    if sep and len(name) > 1:
        if name not in roots:
            raise HostToolError(
                f"unknown root `{name}:`; configured roots: {', '.join(sorted(roots)) or 'none'}"
            )
        root = roots[name].rstrip("\\/")
        sep_char = "\\" if "\\" in root else "/"  # the root's own style: the host is Windows
        return root + (sep_char + rest.replace("/", sep_char) if rest else "")
    return path


def _table(columns: list[str], rows: list[list[Any]]) -> str:
    text = [["" if value is None else str(value) for value in row] for row in rows]
    widths = [max([len(columns[i]), *(len(row[i]) for row in text)]) for i in range(len(columns))]
    lines = [
        "  ".join(name.ljust(width) for name, width in zip(columns, widths, strict=True)).rstrip()
    ]
    lines += [
        "  ".join(v.ljust(w) for v, w in zip(row, widths, strict=True)).rstrip() for row in text
    ]
    return "\n".join(lines)


def run_status(config: dict[str, Any], _args: argparse.Namespace, transport: Transport) -> str:
    services = cast(list[str], config.get("services") or [])
    request: dict[str, Any] = {
        "action": "status",
        "checkouts": config.get("checkouts") or {},
        "health": config.get("health") or {},
        "services": services,
        "latch_path": config.get("latch_path") or "",
    }
    reply = call(config, request, transport)
    lines = [f"host {reply['host']}  {reply['time_utc']}"]
    lines += [f"revision {name}: {value}" for name, value in reply["revisions"].items()]
    lines += [f"service {name}: {value}" for name, value in reply["services"].items()]
    lines += [f"service {name}: not found" for name in services if name not in reply["services"]]
    lines += [f"health {name}: {value}" for name, value in reply["health"].items()]
    latch = reply["maintenance_latch"]
    lines.append(f"maintenance latch: {'SET ' + latch if latch else 'clear'}")
    return "\n".join(lines)


def run_tasks(config: dict[str, Any], args: argparse.Namespace, transport: Transport) -> str:
    reply = call(config, {"action": "tasks", "task_path": _need(config, "task_path")}, transport)
    rows = [
        [row["name"], row["state"], row["last"], row["result"], row["next"]]
        for row in reply["tasks"]
        if (not args.match or args.match.lower() in str(row["name"]).lower())
        and (
            not args.problems
            or row["state"] == "Disabled"
            or row["result"] not in (0, RUNNING, NEVER_RAN)
        )
    ]
    if not rows:
        return "no matching tasks"
    return _table(["task", "state", "last run", "result", "next run"], rows)


def run_sql(config: dict[str, Any], args: argparse.Namespace, transport: Transport) -> str:
    if not READ_ONLY_SQL.match(args.query):
        raise HostToolError(
            "only SELECT, WITH or EXPLAIN statements run here; writes are not a host-tool action"
        )
    request = {
        "action": "sql",
        "db_path": _need(config, "db_path"),
        "query": args.query,
        "limit": args.limit,
    }
    reply = call(config, request, transport)
    if args.json:
        return json.dumps([dict(zip(reply["columns"], row, strict=True)) for row in reply["rows"]])
    out = _table(reply["columns"], reply["rows"])
    return out + (
        f"\n… more rows; first {args.limit} shown (--limit)" if reply["truncated"] else ""
    )


def run_ls(config: dict[str, Any], args: argparse.Namespace, transport: Transport) -> str:
    request = {
        "action": "ls",
        "path": _host_path(config, args.path),
        "match": args.match,
        "limit": args.limit,
    }
    reply = call(config, request, transport)
    rows = [[row["modified"], row["size"], row["name"]] for row in reply["entries"]]
    more = reply["total"] - len(rows)
    out = (
        reply["path"]
        + "\n"
        + (_table(["modified utc", "bytes", "name"], rows) if rows else "(no entries)")
    )
    return out + (f"\n… {more} older entries not shown (--limit)" if more > 0 else "")


def run_read(config: dict[str, Any], args: argparse.Namespace, transport: Transport) -> str:
    request = {
        "action": "read",
        "path": _host_path(config, args.path),
        "grep": args.grep,
        "tail": args.tail,
    }
    reply = call(config, request, transport)
    head = f"{reply['path']}  {reply['size']} bytes  {reply['matched']} lines" + (
        " matched" if args.grep else ""
    )
    if reply["window_only"]:
        head += "  (last 4 MB only)"
    return "\n".join([head, *(f"{number}: {line}" for number, line in reply["lines"])])


def run_procs(config: dict[str, Any], _args: argparse.Namespace, transport: Transport) -> str:
    ports = cast(list[int], config.get("ports") or [])
    reply = call(config, {"action": "procs", "ports": ports}, transport)
    lines = [
        f"listener {row['address']}:{row['port']} pid {row['pid']}" for row in reply["listeners"]
    ]
    lines += [
        f"listener {port}: none"
        for port in ports
        if port not in {r["port"] for r in reply["listeners"]}
    ]
    lines += [
        f"python pid {r['pid']} parent {r['parent']} since {r['started']}: {r['command']}"
        for r in reply["python"]
    ]
    return "\n".join(lines) or "no listeners or Python processes"


# --- check: what needs the owner, in plain English -----------------------------------------------


class Finding(NamedTuple):
    level: str  # "action", "quiet" or "ok"
    text: str
    fix: str = ""  # one line, for an action


def _ask_agent(job: str) -> str:
    query = f"SELECT started_at, reason_code FROM runs WHERE job = '{job}' ORDER BY id DESC"
    return f'Ask an agent to look at: python -m kernel.host sql "{query}" --limit 5'


def _check_services(config: dict[str, Any], got: dict[str, Any]) -> list[Finding]:
    out: list[Finding] = []
    for name in cast(list[str], config.get("services") or SERVICES):
        state = got["services"].get(name, "not found")
        fix = f"Restart {name}: in an administrator PowerShell on Windows, Restart-Service {name}."
        out.append(
            Finding("ok", f"Service {name} is running.")
            if state == "Running"
            else Finding("action", f"Service {name} is not running ({state}).", fix)
        )
    for name, state in got["health"].items():
        url = str(config["health"][name])
        owner = SERVICES[1] if ":8000" in url else SERVICES[0] if ":7421" in url else name
        out.append(
            Finding("ok", f"{name} answers at {url}.")
            if state == "200"
            else Finding(
                "action", f"{name} does not answer at {url} ({state}).", f"Restart {owner}."
            )
        )
    if not got["health"]:
        fix = "Add `health` addresses to ~/.config/earnings-summary/host.json."
        out.append(Finding("action", "No health address is configured, so none was checked.", fix))
    latch = got["maintenance_latch"]
    out.append(
        Finding(
            "action",
            f"The maintenance latch is set: {latch}",
            "If no release is running, ask an agent to finish or roll back the last release.",
        )
        if latch
        else Finding("ok", "The maintenance latch is clear.")
    )
    return out


def _period(spec: dict[str, Any]) -> dt.timedelta:
    """The longest time between two starts of a registered task."""
    if hours := re.fullmatch(r"PT(\d+)H", str(spec.get("interval") or "")):
        return dt.timedelta(hours=int(hours[1]))
    monthly = str(spec["cron"]).split()[-3] != "*"
    return dt.timedelta(days=31 if monthly else 1)


def _late(last: object, now: dt.datetime, spec: dict[str, Any]) -> bool:
    try:
        ran = dt.datetime.strptime(str(last), "%Y-%m-%d %H:%M")
    except ValueError:
        return True
    return now - ran > _period(spec) + GRACE


def _check_task(
    name: str, spec: dict[str, Any], row: dict[str, Any], now: dt.datetime, newest: dict[str, str]
) -> Finding:
    """One task that Windows has switched on."""
    result, last = row["result"], row["last"]
    if result == RUNNING:
        return Finding("ok", f"Task {name} is running now.")
    if result == NEVER_RAN:
        return Finding(
            "quiet", f"Task {name} has not run yet. Next start: {row['next'] or 'none'}."
        )
    if _late(last, now, spec):
        fix = f"Check that Windows was awake, then start {name} once in Task Scheduler."
        return Finding("action", f"Task {name} is overdue. Its last run was {last}.", fix)
    if result != 0:
        if name == "counterread_loop" and newest.get("earnings_loop") == "queued":
            return Finding(
                "quiet", f"Task {name}: Queued (quota) at {last}. It tries again by itself."
            )
        log = name.removeprefix("counterread_") + ".log"
        fix = f"Ask an agent to look at: python -m kernel.host read logs:{log} --tail 60"
        return Finding("action", f"Task {name} ended with code {result} at {last}.", fix)
    missed = f" It missed {row['missed']} earlier." if row.get("missed") else ""
    return Finding("ok", f"Task {name} ran at {last}.{missed}")


def _check_automation(
    name: str,
    spec: dict[str, Any],
    sidecar: dict[str, Any] | None,
    windows: bool,
    now: dt.datetime,
) -> Finding:
    """One task that the registry gives to Antigravity. Whether Antigravity has it switched on is
    not in any file, so a run on file is the only proof."""
    if sidecar is None or not sidecar["valid"]:
        state = "is not installed" if sidecar is None else "has a sidecar.json that cannot be read"
        if windows:
            return Finding("quiet", f"{name}: its Antigravity automation {state}. Windows runs it.")
        fix = f"Create the automation {spec['sidecar_id']} in Antigravity on the Windows desktop."
        return Finding(
            "action", f"{name}: its Antigravity automation {state}, so nothing runs it.", fix
        )
    ran = sidecar["last_event"]
    if windows and ran:
        fix = f"Disable the task {name} in Windows Task Scheduler."
        return Finding("action", f"{name} runs twice: in Antigravity and in Windows.", fix)
    if windows:
        return Finding(
            "quiet",
            f"{name}: installed in Antigravity with no run on file; Windows still runs it. To hand "
            "it over, enable the automation and then disable the Windows task.",
        )
    if sidecar["cron"] != spec["cron"]:
        fix = f"In Antigravity, set the automation's schedule to {spec['cron']}."
        return Finding(
            "action", f"{name}: Antigravity has another schedule than the registry.", fix
        )
    if _late(ran or sidecar["installed"], now, spec):
        fix = f"Open Antigravity on the Windows desktop and enable {sidecar['name']}."
        return Finding("action", f"{name} is overdue. Last run: {ran or 'none on file'}.", fix)
    if ran is None:
        return Finding("quiet", f"{name} has not run yet. Check that it is enabled in Antigravity.")
    return Finding("ok", f"{name} ran in Antigravity at {ran}.")


def _check_schedule(
    rows: list[dict[str, Any]] | None,
    sidecars: list[dict[str, Any]] | None,
    now: dt.datetime,
    newest: dict[str, str],
) -> list[Finding]:
    """The registry's tasks against Windows and Antigravity. ``None`` is a list that could not be
    read: it has its own finding, so nothing is said here about what it would hold."""
    loaded = cast(dict[str, Any], json.loads(REGISTRY.read_text(encoding="utf-8")))
    registry = cast(dict[str, dict[str, Any]], loaded["tasks"])
    held = {str(row["name"]): row for row in rows or []}
    installed = {str(item["id"]): item for item in sidecars or []}
    out: list[Finding] = []
    for name, spec in registry.items():
        row = held.get(name)
        windows = row is not None and row["state"] != "Disabled"
        if row is not None and windows:
            out.append(_check_task(name, spec, row, now, newest))
        elif rows is not None and spec["runner"] == "windows_task_scheduler":
            state = "is not registered" if row is None else "is disabled"
            fix = f"Enable {name} in Windows Task Scheduler."
            if row is None:
                fix = f"Ask an agent to register src/kernel/schedule/{name}.task.xml on Windows."
            out.append(Finding("action", f"Task {name} {state}.", fix))
        if spec["runner"] == "antigravity_automation" and None not in (rows, sidecars):
            sidecar = installed.get(str(spec["sidecar_id"]))
            out.append(_check_automation(name, spec, sidecar, windows, now))
    ours = {spec.get("sidecar_id") for spec in registry.values()}
    for ident, item in installed.items():
        if ident not in ours:
            seen = item["last_event"] or item["last_log"] or "none on file"
            out.append(
                Finding("quiet", f"Other Antigravity automation {item['name']}: last sign {seen}.")
            )
    return out


SIGN_IN = {
    "subscription_cli": ("Claude", "Run claude login in Windows PowerShell."),
    "antigravity_cli": (
        "Antigravity",
        "Open Antigravity on the Windows desktop and sign in. If you have done so since, do "
        "nothing: the next good Antigravity call closes this.",
    ),
    "gemini_api": ("The metered Gemini API", "Ask an agent to check the Gemini key on the host."),
}
INSTALL = {
    "subscription_cli": "In Windows PowerShell, run: irm https://claude.ai/install.ps1 | iex",
    "antigravity_cli": "Install Antigravity with its agy command on Windows, then sign in.",
}


def _check_auth(claude: dict[str, Any], agy: dict[str, Any]) -> list[Finding]:
    state = claude.get("value", "unknown")
    if state == "signed_in":
        out = [Finding("ok", "Claude is signed in.")]
    elif state == "no_cli":
        out = [Finding("action", "The Claude CLI was not found.", INSTALL["subscription_cli"])]
    else:
        said = "is signed out" if state == "signed_out" else "did not say whether it is signed in"
        out = [Finding("action", f"Claude {said}.", SIGN_IN["subscription_cli"][1])]
    found = "is installed" if agy.get("value") else "was not found from this connection"
    return [
        *out,
        Finding(
            "quiet",
            f"The Antigravity CLI {found}. Its sign-in cannot be checked from here and can lapse "
            "while Windows is idle; if it has, a failed call is listed under Action needed.",
        ),
    ]


def _check_runs(got: dict[str, Any]) -> list[Finding]:
    out: list[Finding] = []
    for row in got["failing"]:
        job, reason, transport = str(row["job"]), str(row["reason"]), str(row["transport"])
        count, names = int(row["count"]), ", ".join(map(str, row["tickers"][:6]))
        times = f"{count} time{'s' if count > 1 else ''}, last {str(row['started_at'])[:16]} UTC"
        who, sign_in = SIGN_IN.get(transport, (transport, _ask_agent(job)))
        if reason == "auth":
            out.append(Finding("action", f"{who} refused the sign-in {times}.", sign_in))
        elif reason == "no_cli":
            fix = INSTALL.get(transport, _ask_agent(job))
            out.append(Finding("action", f"{who}'s CLI was not found {times}.", fix))
        elif row["status"] in {"refused", "gate_refused"}:
            text = (
                f"The fact check refused {job.replace('_', ' ')} for {names or 'a report'} {times}."
            )
            fix = "Open the Trust page to see which figure had no source; an agent can repair it."
            out.append(Finding("action", text, fix))
        elif job == "roster":
            fix = "Check that Portfolio Tracker is running and its accounts are linked."
            out.append(Finding("action", f"Portfolio Tracker did not answer {times}.", fix))
        else:
            about = f" for {names}" if names else ""
            why = reason or str(row["status"])
            text = f"{job.replace('_', ' ')} failed{about} ({why}) {times}."
            out.append(Finding("action", text, _ask_agent(job)))
    for row in got["queued"]:
        said = "quota" if row["reason"] == "quota" else "Antigravity unavailable"
        out.append(
            Finding("quiet", f"Queued ({said}): {row['job'].replace('_', ' ')} x{row['count']}.")
        )
    if got["recovered"]:
        out.append(
            Finding("quiet", f"{got['recovered']} earlier failures were followed by a good run.")
        )
    if not got["failing"]:
        out.append(Finding("ok", f"No failure of the last {CHECK_DAYS} days is still open."))
    return out


def run_check(
    config: dict[str, Any], _args: argparse.Namespace, transport: Transport
) -> tuple[str, int]:
    """The checklist, and 1 when something needs the owner. A part that could not be read needs
    action too: an unread part is not a healthy one."""
    request: dict[str, Any] = {
        "action": "check",
        "checkouts": {},
        "health": config.get("health") or {},
        "services": config.get("services") or SERVICES,
        "latch_path": config.get("latch_path") or "",
        "task_path": _need(config, "task_path"),
        "db_path": _need(config, "db_path"),
        "days": CHECK_DAYS,
        "fine": FINE,
        "neutral": NEUTRAL,
        "reports": REPORTS,
    }
    reply = call(config, request, transport)
    parts = {"status": "The services", "tasks": "The Windows tasks", "runs": "The database's runs"}
    parts["sidecars"] = "The Antigravity automations"
    found = [
        Finding(
            "action",
            f"{label} could not be read: {reply[key]['error']}",
            "Run the check again; if it repeats, ask an agent.",
        )
        for key, label in parts.items()
        if "error" in reply[key]
    ]
    runs = reply["runs"].get("value")
    now = dt.datetime.strptime(reply["time_local"], "%Y-%m-%d %H:%M")
    if status := reply["status"].get("value"):
        found += _check_services(config, status)
    found += _check_schedule(
        reply["tasks"].get("value"),
        reply["sidecars"].get("value"),
        now,
        runs["newest"] if runs else {},
    )
    found += _check_auth(reply["claude"], reply["agy"])
    if runs:
        found += _check_runs(runs)
    lines = [f"Windows host check, {reply['time_local']} host time"]
    for level, title in (("action", "Action needed"), ("quiet", "Quiet / no action"), ("ok", "OK")):
        held = [f for f in found if f.level == level]
        lines += ["", f"{title} ({len(held)})"]
        for finding in held:
            lines.append(f"- {finding.text}")
            if finding.fix:
                lines.append(f"  Fix: {finding.fix}")
    return "\n".join(lines), int(any(f.level == "action" for f in found))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m kernel.host", description="Read-only canonical-host tool."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "check", help="what needs the owner on the host, each with its fix (exit 1 when any does)"
    ).set_defaults(run=run_check)
    commands.add_parser(
        "status", help="revisions, services, health routes, maintenance latch"
    ).set_defaults(run=run_status)
    tasks = commands.add_parser("tasks", help="scheduled-task states, last result, next run")
    tasks.add_argument("match", nargs="?", help="substring of the task name")
    tasks.add_argument(
        "--problems", action="store_true", help="only disabled tasks or non-zero last results"
    )
    tasks.set_defaults(run=run_tasks)
    sql = commands.add_parser("sql", help="one read-only statement against the configured database")
    sql.add_argument("query")
    sql.add_argument("--limit", type=int, default=50)
    sql.add_argument("--json", action="store_true", help="rows as JSON objects")
    sql.set_defaults(run=run_sql)
    ls = commands.add_parser("ls", help="list a host directory, newest first")
    ls.add_argument("path", help="host path, or `<checkout>:relative/path`, or `logs:`")
    ls.add_argument("--match", help="substring of the entry name")
    ls.add_argument("--limit", type=int, default=30)
    ls.set_defaults(run=run_ls)
    read = commands.add_parser("read", help="tail or search one host text file")
    read.add_argument("path", help="host path, or `<checkout>:relative/path`, or `logs:name`")
    read.add_argument("--grep", help="case-insensitive regular expression")
    read.add_argument("--tail", type=int, default=40, help="last N (matching) lines")
    read.set_defaults(run=run_read)
    commands.add_parser("procs", help="service listeners and Python processes").set_defaults(
        run=run_procs
    )
    return parser


def main(argv: list[str] | None = None, transport: Transport = ssh_transport) -> int:
    args = build_parser().parse_args(argv)
    try:
        done: str | tuple[str, int] = args.run(load_config(), args, transport)
    except HostToolError as exc:
        print(f"host: {exc}", file=sys.stderr)
        return 1
    text, code = (done, 0) if isinstance(done, str) else done
    print(text)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
