"""execution/fetch_index_valuations.py — refresh point-in-time index/ETF valuation multiples.

Pulls trailing/forward P/E and yield from Yahoo Finance for benchmark sleeves and
held ETFs, persisting to ``data/index_valuations.json`` via
``allocation.index_valuation``. Preserves last-good entries on failure.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from allocation.index_valuation import (  # noqa: E402
    DEFAULT_BENCHMARK_SLEEVES,
    refresh_index_valuations,
)
from portfolio_weights import read_materialized_weights  # noqa: E402


def default_state_root() -> Path:
    """Resolve the product-state root from ``EARNINGS_SUMMARY_DB_PATH`` when set."""
    env_db = os.environ.get("EARNINGS_SUMMARY_DB_PATH", "").strip()
    if env_db:
        db_path = Path(env_db).resolve()
        if db_path.parent.name.lower() == "data":
            return db_path.parent.parent
    return PROJECT_ROOT


def _default_tickers(repo_root: Path) -> tuple[str, ...]:
    base = [ticker for ticker, _, _ in DEFAULT_BENCHMARK_SLEEVES]
    held = [
        t.upper()
        for t, w in sorted(read_materialized_weights(repo_root).items())
        if w > 0.0 and t.upper() not in {"USD", "CASH", "CURRENCY", "CUR:USD", "FDRXX"}
    ]
    return tuple(dict.fromkeys([*base, *held]))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=None)
    parser.add_argument("--tickers", nargs="*", default=None)
    args = parser.parse_args(argv)

    repo_root = args.repo_root.resolve() if args.repo_root is not None else default_state_root()
    tickers = tuple(args.tickers) if args.tickers is not None else _default_tickers(repo_root)
    snapshot = refresh_index_valuations(repo_root, tickers)
    if snapshot is None:
        print(json.dumps({"status": "unavailable", "entries": 0}, sort_keys=True))
        return 1
    print(
        json.dumps(
            {
                "status": "ok",
                "captured_at": snapshot.captured_at.isoformat(),
                "entries": len(snapshot.entries),
                "tickers": sorted(snapshot.entries),
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
