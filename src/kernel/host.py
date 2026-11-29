"""Read-only command-line tool for the canonical host: `python -m kernel.host <action>`.

It replaces hand-written `ssh` for the actions that agents repeat most. The route and
the host paths come from a private configuration file outside this repository
(`EARNINGS_SUMMARY_HOST_CONFIG`, default `~/.config/earnings-summary/host.json`).
Nothing here writes to the host. Deploys, task changes and file copies stay with
`directives/agent_host_operations.md` and need the owner's approval.

Configuration keys: `ssh_config`, `ssh_alias`, `python`, `db_path`, `checkouts`
(name to path), `log_dir`, `task_path`, `services`, `health` (name to loopback URL),
`ports`, `latch_path`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

DEFAULT_CONFIG = Path("~/.config/earnings-summary/host.json")
REQUIRED = ("ssh_config", "ssh_alias", "python")
READ_ONLY_SQL = re.compile(r"^\s*(select|with|explain)\b", re.I)
PAYLOAD = Path(__file__).with_name("host_remote.py")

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
            or row["result"] not in (0, 267009, 267011)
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m kernel.host", description="Read-only canonical-host tool."
    )
    commands = parser.add_subparsers(dest="command", required=True)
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
        print(args.run(load_config(), args, transport))
    except HostToolError as exc:
        print(f"host: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
