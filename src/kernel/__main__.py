"""Kernel CLI: ``python -m kernel <command>``. P1 has one command, ``import``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from kernel.legacy_import import run_import


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kernel")
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("import", help="build a kernel database from a legacy database")
    build.add_argument(
        "--legacy-db", type=Path, required=True, help="legacy database, opened read-only"
    )
    build.add_argument("--out", type=Path, required=True, help="new kernel database file")
    build.add_argument("--report", type=Path, required=True, help="import report JSON")
    build.add_argument("--replace", action="store_true", help="replace an existing --out file")
    build.add_argument("--portfolio-list-type", default="portfolio")
    build.add_argument(
        "--source-root", type=Path, help="root that legacy document paths resolve under"
    )
    build.add_argument("--blobs-dir", type=Path, help="content-addressed copy target for raw bytes")
    args = parser.parse_args(argv)

    if args.out.exists() and not args.replace:
        print(f"refusing to replace {args.out}; pass --replace", file=sys.stderr)
        return 2
    if (args.source_root is None) != (args.blobs_dir is None):
        print("--source-root and --blobs-dir go together", file=sys.stderr)
        return 2
    report = run_import(
        args.legacy_db,
        args.out,
        portfolio_list_type=args.portfolio_list_type,
        source_root=args.source_root,
        blobs_dir=args.blobs_dir,
    )
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report.to_json(), indent=2, sort_keys=True) + "\n")
    portfolio = report.portfolio
    print(
        f"facts={report.kernel.get('table_counts', {}).get('facts')} "
        f"portfolio_mapped={portfolio.get('mapped_share')} pass={portfolio.get('pass')} "
        f"problems={len(report.problems)} seconds={report.elapsed_seconds:.0f}"
    )
    return 0 if not report.problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
