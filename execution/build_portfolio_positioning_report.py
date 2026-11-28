"""execution/build_portfolio_positioning_report.py — headless Portfolio Positioning & Risk CLI.

Builds the canonical JSON, Markdown, and standalone HTML (with inline SVG visual
aids) report for the full portfolio (active equities + passive ETFs + cash).

Requires an explicit ``--db-path`` or ``EARNINGS_SUMMARY_DB_PATH`` (never uses a
checkout-local ``data/portfolio.db``).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from allocation.positioning_render import (  # noqa: E402
    render_positioning_markdown,
    render_positioning_standalone_html,
)
from allocation.positioning_report import build_portfolio_positioning_report  # noqa: E402
from db_paths import require_product_db_path  # noqa: E402
from integrations.portfolio_allocation import fetch_portfolio_allocation  # noqa: E402
from integrations.portfolio_tracker_client import (  # noqa: E402
    fetch_live_portfolio,
    fetch_portfolio_analytics,
    fetch_transaction_history,
)


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp", prefix=f"{path.stem}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _refresh_upstream_data(repo_root: Path, db_path: Path) -> None:
    py = sys.executable
    commands = (
        [
            py,
            str(SCRIPT_DIR / "fetch_macro_series.py"),
            "--repo-root",
            str(repo_root),
            "--db-path",
            str(db_path),
        ],
        [py, str(SCRIPT_DIR / "fetch_factor_proxies.py"), "--repo-root", str(repo_root)],
        [py, str(SCRIPT_DIR / "fetch_index_valuations.py"), "--repo-root", str(repo_root)],
        [
            py,
            str(SCRIPT_DIR / "compute_macro_sensitivities.py"),
            "--full-book",
            "--repo-root",
            str(repo_root),
            "--db-path",
            str(db_path),
        ],
    )
    for cmd in commands:
        subprocess.run(cmd, check=False)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=PROJECT_ROOT)
    parser.add_argument("--db-path", type=Path, default=None)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Destination directory (default: <repo-root>/output/portfolio_positioning)",
    )
    parser.add_argument(
        "--format",
        choices=("all", "json", "md", "html"),
        default="all",
    )
    parser.add_argument(
        "--api-url",
        default=None,
        help="Optional live portfolio-tracker URL (e.g. http://127.0.0.1:8000)",
    )
    parser.add_argument(
        "--refresh-data",
        action="store_true",
        help="Refresh macro series, ETF proxies, valuations, and full-book betas before building",
    )
    args = parser.parse_args(argv)

    repo_root = args.repo_root.resolve()
    try:
        db_path = require_product_db_path(repo_root, explicit=args.db_path)
    except ValueError as exc:
        parser.error(str(exc))
    if not db_path.is_file():
        parser.error(f"Database file does not exist: {db_path}")

    if args.refresh_data:
        _refresh_upstream_data(repo_root, db_path)

    live_portfolio = None
    transactions = None
    analytics = None
    allocation = None
    if args.api_url:
        live_portfolio = fetch_live_portfolio(api_url=args.api_url, transactions_limit=500)
        transactions = fetch_transaction_history(api_url=args.api_url, limit=500)
        analytics = fetch_portfolio_analytics(
            api_url=args.api_url, only={"performance", "positioning"}
        )
        allocation = fetch_portfolio_allocation(api_url=args.api_url)

    report = build_portfolio_positioning_report(
        repo_root=repo_root,
        db_path=db_path,
        live_portfolio=live_portfolio,
        transactions=transactions,
        analytics=analytics,
        allocation=allocation,
    )

    out_dir = (args.output_dir or (repo_root / "output" / "portfolio_positioning")).resolve()
    written: dict[str, str] = {}
    if args.format in {"all", "json"}:
        p_json = out_dir / "positioning_report.json"
        _atomic_write(p_json, report.model_dump_json(indent=2))
        written["json"] = str(p_json)
    if args.format in {"all", "md"}:
        p_md = out_dir / "positioning_report.md"
        _atomic_write(p_md, render_positioning_markdown(report))
        written["md"] = str(p_md)
    if args.format in {"all", "html"}:
        p_html = out_dir / "positioning_report.html"
        _atomic_write(p_html, render_positioning_standalone_html(report))
        written["html"] = str(p_html)

    print(
        json.dumps(
            {
                "status": "ok",
                "as_of": report.as_of,
                "written": written,
                "receipts": [r.model_dump(mode="json") for r in report.data_receipts],
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
