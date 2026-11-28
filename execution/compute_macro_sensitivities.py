"""execution/compute_macro_sensitivities.py — regress ticker returns on macros.

For each ticker × series_id pair, downloads the most recent N years of
ticker prices (from the existing FMP price chart JSON, since that's already
on disk) plus the macro_series rows, downsamples both to weekly closes, and
fits an OLS regression of ticker log-returns on macro log-returns. The
resulting (beta, r^2, n_obs) tuple is upserted into macro_sensitivities.

The math lives in src/macro_store.compute_sensitivities — this script is
just wiring (load prices, load series, persist).

CLI:
    python execution/compute_macro_sensitivities.py --ticker AMZN
    python execution/compute_macro_sensitivities.py --portfolio
    python execution/compute_macro_sensitivities.py --all
    python execution/compute_macro_sensitivities.py --ticker AMZN --lookback-days 504

Default lookback is 252 trading days (~1 year). Pass `--lookback-days 756`
to also write a 3-year row (the unique constraint keys on lookback so the
two rows coexist).

Exit code 0 if at least one (ticker, series) pair was persisted; 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from contextlib import nullcontext
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from allocation.price_history import load_daily_closes
from db_paths import db_path_context
from macro_series import REGISTRY
from macro_store import (
    RATE_SERIES_IDS,
    compute_sensitivities,
    fetch_series,
    persist_rate_sensitivity,
    upsert_sensitivity,
)
from portfolio_weights import read_materialized_weights
from run_lock import hold_run_lock
from sqlite_runtime import SQLiteConnectionRole, connect_sqlite

PROJECT_ROOT = Path(__file__).resolve().parents[1]
log = logging.getLogger("compute_macro_sensitivities")

DEFAULT_LOOKBACK = 252
_CASH_TICKERS = frozenset({"USD", "CASH", "CURRENCY", "CUR:USD", "SGOV", "FDRXX"})


def _load_ticker_prices(ticker: str, repo_root: Path) -> list[tuple[date, float]]:
    """Read daily closes from FMP price-chart cache or factor_proxies store."""
    return load_daily_closes(ticker, repo_root)


def _load_macro_series(
    series_id: str, lookback_days: int, *, db_path: Path | None = None
) -> list[tuple[date, float]]:
    pts = fetch_series(series_id=series_id, lookback_days=lookback_days * 2, db_path=db_path)
    pts_sorted = sorted(pts, key=lambda p: p.rate_date)
    return [(p.rate_date, p.value) for p in pts_sorted]


def _tracked_tickers(db_path: Path, list_types: tuple[str, ...]) -> list[str]:
    placeholders = ",".join("?" for _ in list_types)
    conn = connect_sqlite(db_path, role=SQLiteConnectionRole.READ_ONLY)
    try:
        rows = conn.execute(
            f"SELECT ticker FROM tracked_companies WHERE archived_at IS NULL AND list_type IN ({placeholders}) ORDER BY ticker",
            list_types,
        ).fetchall()
        return [str(r[0]).upper() for r in rows]
    finally:
        conn.close()


def _select_tickers(args: argparse.Namespace, repo_root: Path, db_path: Path) -> list[str]:
    if args.ticker:
        return [str(args.ticker).upper()]
    import db

    if args.portfolio:
        return _tracked_tickers(db_path, ("portfolio",))
    if args.full_book:
        selected = set(_tracked_tickers(db_path, ("portfolio",)))
        weights = read_materialized_weights(repo_root)
        selected.update(
            t.upper() for t, w in weights.items() if w > 0 and t.upper() not in _CASH_TICKERS
        )
        return sorted(selected)
    if args.all:
        return _tracked_tickers(db_path, tuple(db.ACTIVE_LIST_TYPES))
    return []


def _run_one_ticker(
    ticker: str,
    *,
    lookback_days: int,
    repo_root: Path,
    db_path: Path,
    dry_run: bool,
) -> dict[str, tuple[float, float, int]]:
    prices = _load_ticker_prices(ticker, repo_root)
    if not prices:
        log.warning(
            {"event": "macro_sens_no_prices", "ticker": ticker, "lookback_days": lookback_days}
        )
        return {}
    series_data: dict[str, list[tuple[date, float]]] = {}
    for sid in REGISTRY:
        rows = _load_macro_series(sid, lookback_days, db_path=db_path)
        if rows:
            series_data[sid] = rows
    if not series_data:
        log.warning(
            {"event": "macro_sens_no_series", "ticker": ticker, "lookback_days": lookback_days}
        )
        return {}
    results = compute_sensitivities(
        ticker_prices=prices,
        series_lookups=series_data,
        lookback_days=lookback_days,
    )
    if not results or dry_run:
        return results
    persisted: dict[str, tuple[float, float, int]] = {}
    for sid, (beta, r_sq, n) in results.items():
        if sid in RATE_SERIES_IDS:
            row_id = persist_rate_sensitivity(
                ticker=ticker,
                series_id=sid,
                ticker_prices=prices,
                series_points=series_data[sid],
                lookback_days=lookback_days,
                db_path=db_path,
            )
        else:
            row_id = upsert_sensitivity(
                ticker=ticker,
                series_id=sid,
                beta=beta,
                r_squared=r_sq,
                n_obs=n,
                lookback_window_days=lookback_days,
                db_path=db_path,
            )
        if row_id is not None:
            persisted[sid] = (beta, r_sq, n)
    return persisted


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--ticker", help="Single ticker (e.g. AMZN).")
    group.add_argument("--portfolio", action="store_true", help="All portfolio holdings.")
    group.add_argument(
        "--full-book",
        action="store_true",
        help="Union of portfolio companies and held non-cash ETFs in portfolio_weights.json.",
    )
    group.add_argument("--all", action="store_true", help="All active-universe tickers.")
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=DEFAULT_LOOKBACK,
        help=f"Trading days of weekly-returns history. Default {DEFAULT_LOOKBACK}.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Compute but don't persist.")
    parser.add_argument("--repo-root", type=Path, default=PROJECT_ROOT)
    parser.add_argument("--db-path", type=Path, default=os.environ.get("EARNINGS_SUMMARY_DB_PATH"))
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    repo_root = args.repo_root.resolve()
    if args.db_path is None or not Path(args.db_path).is_file():
        parser.error(
            "--db-path or EARNINGS_SUMMARY_DB_PATH must name an existing authoritative database"
        )
    with (
        db_path_context(args.db_path),
        (
            nullcontext()
            if args.dry_run
            else hold_run_lock(args.db_path, owner="compute_macro_sensitivities")
        ),
    ):
        return _run(args, repo_root)


def _run(args: argparse.Namespace, repo_root: Path) -> int:
    db_path = Path(args.db_path)
    tickers = _select_tickers(args, repo_root, db_path)
    if not tickers:
        print("No tickers selected.", file=sys.stderr)
        return 2

    summary: dict[str, dict[str, list[float]]] = {}
    total_pairs = 0
    for t in tickers:
        results = _run_one_ticker(
            t,
            lookback_days=args.lookback_days,
            repo_root=repo_root,
            db_path=db_path,
            dry_run=args.dry_run,
        )
        if results:
            total_pairs += len(results)
            summary[t] = {
                sid: [round(beta, 4), round(r_sq, 4), float(n)]
                for sid, (beta, r_sq, n) in results.items()
            }
        else:
            summary[t] = {}
    print(
        json.dumps(
            {
                "lookback_days": args.lookback_days,
                "tickers_processed": len(tickers),
                "pairs_persisted": 0 if args.dry_run else total_pairs,
                "pairs_computed_dry_run": total_pairs if args.dry_run else None,
                "dry_run": args.dry_run,
                "per_ticker": summary,
            },
            indent=2,
        )
    )
    return 0 if total_pairs > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
