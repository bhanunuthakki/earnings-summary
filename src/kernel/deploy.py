"""Release one reviewed commit to the canonical host: `python -m kernel.deploy <action>`.

`plan <sha>` reads only: local git (on `origin/main`, CI green, the target schema from
`git show <sha>:src/kernel/store.py`) and one SSH round trip to the host. It prints GO
(exit 0) or BLOCKED (exit 2) with the runbook reasons (`directives/agent_host_operations.md`).

`apply` and `rollback` change the host. Each refuses without `--apply`, asks for the short
commit id unless `--yes`, sends one SSH round trip (`kernel/deploy_remote.py` re-runs every
guard there) and writes a receipt without secrets to `.tmp/releases/`.

The route comes from `kernel.host.load_config`. Deploy keys sit under `deploy`: `checkout`
(a `checkouts` name), `service`, optional `python` (the host kernel venv), `backup_dir` (for a
migration), `doctor` (`since`, `backups`, `root`), `health_timeout`, `window_minutes` and
`tasks`. The top-level `db_path`, `latch_path`, `health` and `task_path` are reused.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from kernel import deploy_remote
from kernel.host import HostToolError, Transport, load_config, ssh_transport

PAYLOAD = Path(__file__).with_name("deploy_remote.py")
REPO = Path(__file__).resolve().parents[2]
RECEIPTS = REPO / ".tmp" / "releases"
GREEN = {"success", "skipped", "neutral"}
GO, BLOCKED = 0, 2
RECEIPT_KEYS = (
    "action",
    "verdict",
    "sha",
    "expect_head",
    "host",
    "head_before",
    "head_after",
    "db_schema_before",
    "db_schema_after",
    "target_schema",
    "migrated",
    "rolled_back",
    "rollback_healthy",
    "health",
    "blockers",
    "steps",
    "doctor",
    "restore_instructions",
    "started_utc",
    "finished_utc",
    "seconds",
)

Ask = Callable[[str], str]


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=60, check=False
    )


def resolve(repo: Path, ref: str) -> str:
    """The full commit id of `ref` in the local clone."""
    done = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if done.returncode != 0:
        raise HostToolError(f"{ref} is not a commit in {repo}; run `git fetch origin` first")
    return done.stdout.strip()


def target_schema(repo: Path, sha: str) -> int | None:
    done = _git(repo, "show", f"{sha}:{deploy_remote.STORE_PATH}")
    return deploy_remote.schema_version(done.stdout) if done.returncode == 0 else None


def ci_blockers(payload: Any) -> list[dict[str, str]]:
    """Blockers from a GitHub `commits/<sha>/check-runs` reply."""
    runs = cast(list[dict[str, Any]], dict(payload or {}).get("check_runs") or [])
    if not runs:
        return [{"code": "ci_missing", "detail": "no CI check runs for this commit"}]
    found: list[dict[str, str]] = []
    for run in runs:
        name = str(run.get("name"))
        if run.get("status") != "completed":
            found.append({"code": "ci_pending", "detail": f"{name} is {run.get('status')}"})
        elif run.get("conclusion") not in GREEN:
            found.append({"code": "ci_failed", "detail": f"{name}: {run.get('conclusion')}"})
    return found


def _ci_check(repo: Path, sha: str) -> list[dict[str, str]]:
    try:
        done = subprocess.run(
            ["gh", "api", f"repos/{{owner}}/{{repo}}/commits/{sha}/check-runs?per_page=100"],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [{"code": "ci_unknown", "detail": f"gh unavailable: {exc.__class__.__name__}"}]
    if done.returncode != 0:
        detail = deploy_remote.redact(done.stderr.strip(), 200)
        return [{"code": "ci_unknown", "detail": f"gh api failed: {detail}"}]
    try:
        return ci_blockers(json.loads(done.stdout))
    except ValueError:
        return [{"code": "ci_unknown", "detail": "gh api sent no JSON"}]


def local_blockers(repo: Path, sha: str, args: argparse.Namespace) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    if not args.skip_main_check and (
        _git(repo, "merge-base", "--is-ancestor", sha, "origin/main").returncode != 0
    ):
        found.append({"code": "not_on_main", "detail": f"{sha[:12]} is not on origin/main"})
    if not args.skip_ci_check:
        found += _ci_check(repo, sha)
    return found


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


def _settings(config: dict[str, Any]) -> dict[str, Any]:
    return cast(dict[str, Any], config.get("deploy") or {})


def base_request(config: dict[str, Any], action: str) -> dict[str, Any]:
    """The host request from the configuration. No command text is ever sent."""
    settings = _settings(config)
    checkouts = cast(dict[str, str], config.get("checkouts") or {})
    name = str(settings.get("checkout") or "")
    if name not in checkouts:
        raise HostToolError(
            f"host configuration lacks `deploy.checkout` naming one of: {', '.join(checkouts)}"
        )
    if not settings.get("service"):
        raise HostToolError("host configuration lacks `deploy.service`")
    if not config.get("db_path"):
        raise HostToolError("host configuration lacks `db_path`, which a release needs")
    request: dict[str, Any] = {
        "action": action,
        "checkout": checkouts[name],
        "service": settings["service"],
        "db_path": config["db_path"],
        "latch_path": config.get("latch_path") or "",
        "health": config.get("health") or {},
        "task_path": config.get("task_path") or "\\",
        "guard_tasks": settings.get("tasks") or list(deploy_remote.GUARD_TASKS),
        "window_minutes": int(settings.get("window_minutes", 10)),
        "health_timeout": int(settings.get("health_timeout", 60)),
    }
    for key, field in (("python", "kernel_python"), ("backup_dir", "backup_dir")):
        if settings.get(key):
            request[field] = settings[key]
    if settings.get("doctor"):
        request["doctor"] = settings["doctor"]
    return request


def _lines(items: list[dict[str, str]]) -> list[str]:
    return [f"  - {item['code']}: {item['detail']}" for item in items]


def run_plan(
    config: dict[str, Any], args: argparse.Namespace, transport: Transport
) -> tuple[int, str]:
    repo = Path(args.repo)
    sha = resolve(repo, args.sha)
    schema = target_schema(repo, sha)
    found = local_blockers(repo, sha, args)
    if schema is None:
        found.append({"code": "schema_unknown", "detail": "no SCHEMA_VERSION at the target"})
    request = {**base_request(config, "plan"), "sha": sha, "fetch": bool(args.fetch)}
    state = cast(dict[str, Any], call(config, request, transport)["state"])
    head = str(state["head"])
    if state.get("is_fast_forward") is None:  # the host lacks the commit: decide locally
        known = _git(repo, "cat-file", "-e", f"{head}^{{commit}}").returncode == 0
        state["is_fast_forward"] = (
            _git(repo, "merge-base", "--is-ancestor", head, sha).returncode == 0 if known else None
        )
    found += deploy_remote.blockers(
        state,
        sha=sha,
        expect_head=args.expect_head or "",
        target_schema=schema,
        migrate=args.migrate,
        window_minutes=int(request["window_minutes"]),
        overrides=args.override or [],
    )
    notes: list[str] = []
    if state.get("is_fast_forward") is None:
        notes.append("fast-forward unknown here (host HEAD not in this clone); apply re-checks")
    current = state.get("db_schema_version")
    if isinstance(current, int) and isinstance(schema, int) and schema > current:
        notes.append(f"migration v{current} -> v{schema} runs `kernel migrate` (service stopped)")
    verdict = "BLOCKED" if found else "GO"
    tasks = cast(dict[str, dict[str, Any]], state.get("tasks") or {})
    lines = [
        f"{verdict}: release {sha[:12]} to {state.get('host') or 'host'} at {state['local_time']}",
        f"host HEAD {head[:12]}  fast-forward {state.get('is_fast_forward')}",
        f"schema db v{current}  target v{schema}  migrate {args.migrate}",
        f"service {state.get('service_status')} pid {state.get('service_pid')} "
        f"since {state.get('service_start_time')}",
        *(f"health {name}: {value}" for name, value in dict(state.get("health") or {}).items()),
        *(
            f"task {name}: {task.get('state')} next {task.get('next')}"
            for name, task in tasks.items()
        ),
        *(f"note: {note}" for note in notes),
    ]
    if found:
        lines += ["blockers:", *_lines(found)]
    if args.json:
        payload = {"verdict": verdict, "sha": sha, "blockers": found, "state": state}
        return (BLOCKED if found else GO), json.dumps(payload, default=str)
    return (BLOCKED if found else GO), "\n".join(lines)


def _confirm(args: argparse.Namespace, sha: str, verb: str, ask: Ask) -> str | None:
    """None when confirmed, else the refusal."""
    if not args.apply:
        return f"refused: {verb} changes the live host; add --apply (run `plan` first)"
    if args.yes:
        return None
    short = sha[:7]
    typed = ask(f"{verb} {sha[:12]} on the live host. Type {short} to continue: ").strip()
    return None if typed == short else "refused: the typed commit id did not match"


def sanitize(result: dict[str, Any]) -> dict[str, Any]:
    """Only the receipt keys, with credentials in URLs masked."""
    kept = {key: result[key] for key in RECEIPT_KEYS if key in result}
    return cast(dict[str, Any], json.loads(deploy_remote.redact(json.dumps(kept), 10**7)))


def write_receipt(folder: Path, result: dict[str, Any]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    path = folder / f"{stamp}-{str(result.get('sha') or 'unknown')[:7]}.json"
    path.write_text(json.dumps(sanitize(result), indent=2, default=str) + "\n", encoding="utf-8")
    return path


def _report(result: dict[str, Any], receipt: Path) -> tuple[int, str]:
    verdict = str(result.get("verdict"))
    lines = [
        f"{verdict.upper()}: {result.get('action')} {str(result.get('sha'))[:12]} "
        f"(HEAD {str(result.get('head_before'))[:12]} -> {str(result.get('head_after'))[:12]})",
        *(
            f"  {'ok ' if step['ok'] else 'FAIL'} {step['step']} {step['seconds']}s"
            + (f": {step['detail']}" if step["detail"] and not step["ok"] else "")
            for step in cast(list[dict[str, Any]], result.get("steps") or [])
        ),
        *_lines(cast(list[dict[str, str]], result.get("blockers") or [])),
        *(f"  {line}" for line in cast(list[str], result.get("restore_instructions") or [])),
        f"receipt {receipt}",
    ]
    code = {"applied": 0, "blocked": BLOCKED}.get(verdict, 1)
    return code, "\n".join(lines)


def run_apply(
    config: dict[str, Any], args: argparse.Namespace, transport: Transport, ask: Ask
) -> tuple[int, str]:
    repo = Path(args.repo)
    sha = resolve(repo, args.sha)
    if not args.apply:
        return BLOCKED, _confirm(args, sha, "release", ask) or ""
    found = local_blockers(repo, sha, args)
    if found:
        return BLOCKED, "\n".join(["BLOCKED before contacting the host:", *_lines(found)])
    refusal = _confirm(args, sha, "release", ask)
    if refusal:
        return BLOCKED, refusal
    overrides: list[str] = args.override or []
    request: dict[str, Any] = {
        **base_request(config, "apply"),
        "sha": sha,
        "expect_head": _full(repo, args.expect_head),
        "migrate": bool(args.migrate),
        "overrides": overrides,
    }
    result = call(config, request, transport)
    return _report(result, write_receipt(Path(args.receipts), result))


def run_rollback(
    config: dict[str, Any], args: argparse.Namespace, transport: Transport, ask: Ask
) -> tuple[int, str]:
    repo = Path(args.repo)
    to = _full(repo, args.to)
    refusal = _confirm(args, to, "roll back to", ask)
    if refusal:
        return BLOCKED, refusal
    overrides: list[str] = args.override or []
    request: dict[str, Any] = {
        **base_request(config, "rollback"),
        "to_sha": to,
        "expect_head": _full(repo, args.expect_head),
        "overrides": overrides,
    }
    result = call(config, request, transport)
    return _report(result, write_receipt(Path(args.receipts), result))


def _full(repo: Path, ref: str) -> str:
    """The local full id when this clone knows `ref`; else `ref` as given (the host checks)."""
    try:
        return resolve(repo, ref)
    except HostToolError:
        if not re.fullmatch(r"[0-9a-fA-F]{7,64}", ref):
            raise
        return ref.lower()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m kernel.deploy", description="Release one commit to the canonical host."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    def common(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--repo", default=str(REPO), help="local clone (default: this one)")
        sub.add_argument(
            "--override",
            action="append",
            choices=sorted(deploy_remote.OVERRIDES),
            help="emergency only: waive the task-window or active-job guard",
        )

    plan = commands.add_parser("plan", help="read-only GO/BLOCKED preflight")
    plan.add_argument("sha")
    plan.add_argument("--expect-head", help="also block unless host HEAD is this commit")
    plan.add_argument("--migrate", action="store_true", help="a schema change is intended")
    plan.add_argument("--fetch", action="store_true", help="host fetches the commit (objects only)")
    plan.add_argument("--skip-main-check", action="store_true")
    plan.add_argument("--skip-ci-check", action="store_true")
    plan.add_argument("--json", action="store_true")
    common(plan)
    apply = commands.add_parser("apply", help="fast-forward, restart, verify (needs --apply)")
    apply.add_argument("sha")
    apply.add_argument("--expect-head", required=True, help="the host HEAD this release replaces")
    apply.add_argument("--migrate", action="store_true", help="run `kernel migrate` if needed")
    apply.add_argument("--skip-main-check", action="store_true")
    apply.add_argument("--skip-ci-check", action="store_true")
    common(apply)
    back = commands.add_parser("rollback", help="reset --keep to an earlier commit (needs --apply)")
    back.add_argument("--to", required=True, help="the earlier commit")
    back.add_argument("--expect-head", required=True, help="the host HEAD being rolled back")
    common(back)
    for sub in (apply, back):
        sub.add_argument("--apply", action="store_true", help="really change the live host")
        sub.add_argument("--yes", action="store_true", help="skip the typed confirmation")
        sub.add_argument("--receipts", default=str(RECEIPTS), help="receipt folder")
    return parser


def main(
    argv: list[str] | None = None,
    transport: Transport = ssh_transport,
    ask: Ask = input,
    config: dict[str, Any] | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    try:
        chosen = config if config is not None else load_config()
        if args.command == "plan":
            code, text = run_plan(chosen, args, transport)
        elif args.command == "apply":
            code, text = run_apply(chosen, args, transport, ask)
        else:
            code, text = run_rollback(chosen, args, transport, ask)
    except HostToolError as exc:
        print(f"deploy: {exc}", file=sys.stderr)
        return 1
    print(text)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
