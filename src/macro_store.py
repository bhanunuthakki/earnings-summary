"""Read/write API for macro_series + macro_sensitivities.

Mirrors the shape of `predictions_store.py`:
  - Single-file write surface, every function takes an optional db_path so
    callers (tests, alt-roots) can target a non-default DB.
  - Returns None / [] on missing DB rather than raising â€” callers compose
    these into pipelines that should degrade quietly when a table isn't
    migrated yet.
  - Idempotent inserts via the natural key (`uq_macro_series`,
    `uq_macro_sens`); a re-fetch updates the value in place.

Public surface:
  upsert_series_value(series_id, rate_date, value, source) -> id | None
  fetch_series(series_id, lookback_days=None) -> list[(date, value)]  newest first
  upsert_sensitivity(ticker, series_id, beta, r_squared, lookback) -> id | None
  fetch_sensitivities(ticker) -> list[Sensitivity]
  compute_sensitivities(ticker, ticker_prices, series_ids, lookback_days)
      -> dict[series_id, (beta, r_squared, n_obs)]

The compute_sensitivities helper is pure: it consumes ticker price history +
the registry's series ids and regresses weekly returns. No DB writes â€” the
caller decides whether to persist (and the CLI driver does). This keeps the
math testable without setting up the schema.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from db_paths import resolve_db_path
from sqlite_runtime import SQLiteConnectionRole, connect_sqlite

log = logging.getLogger(__name__)


@dataclass(slots=True)
class SeriesPoint:
    rate_date: date
    value: float
    source: str


@dataclass(frozen=True, slots=True)
class SeriesValue:
    """One validated value staged by a provider before database mutation."""

    series_id: str
    rate_date: date
    value: float
    source: str

    def __post_init__(self) -> None:
        if not self.series_id.strip():
            raise ValueError("macro series_id is required")
        if not self.source.strip():
            raise ValueError("macro source is required")
        if not math.isfinite(self.value):
            raise ValueError("macro value must be finite")


@dataclass(frozen=True, slots=True)
class SeriesWriteReceipt:
    """Value-change-aware result of one atomic staged batch."""

    inserted: int
    updated: int
    unchanged: int


class SeriesBatchWriteError(RuntimeError):
    """The staged macro batch could not be committed atomically."""


@dataclass(slots=True)
class Sensitivity:
    id: int
    ticker: str
    series_id: str
    beta: float
    r_squared: float | None
    lookback_window_days: int
    computed_at: datetime
    # Observations behind the regression (migration 0184). None on legacy rows
    # written before the column existed â€” consumers treat None as "unknown"
    # (the rÂ² floor still applies; the n floor only when n is known).
    n_obs: int | None = None
    metric_version: str = "legacy_unversioned"
    shock_unit: str = "log_return"
    return_unit: str = "log_return"
    input_sha: str | None = None
    source_as_of: str | None = None


# ---------------------------------------------------------------------------
# Connection helpers â€” same pattern as predictions_store
# ---------------------------------------------------------------------------


def _open(db_path: Path | str | None, *, expect_table: str) -> sqlite3.Connection | None:
    try:
        path = resolve_db_path(db_path)
        if path is None or not Path(path).exists():
            return None
        conn = connect_sqlite(
            path,
            role=SQLiteConnectionRole.WRITER,
            schema_preflight=True,
        )
        conn.row_factory = sqlite3.Row
        present = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (expect_table,),
        ).fetchone()
        if present is None:
            conn.close()
            return None
        return conn
    except (sqlite3.Error, OSError):
        return None


def _parse_date(raw: object) -> date | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if isinstance(raw, datetime):
        return raw.date()
    try:
        s = str(raw)
        # SQLite returns DATE as 'YYYY-MM-DD'; tolerate full ISO timestamps too.
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# macro_series â€” write + read
# ---------------------------------------------------------------------------


def upsert_series_value(
    *,
    series_id: str,
    rate_date: date,
    value: float,
    source: str = "FMP",
    db_path: Path | str | None = None,
) -> int | None:
    """Insert or update one (series_id, rate_date) row. Returns the row id.

    Re-fetches with a different value update the row rather than creating
    a duplicate (idempotent on the natural key)."""
    try:
        upsert_series_values(
            (
                SeriesValue(
                    series_id=series_id,
                    rate_date=rate_date,
                    value=float(value),
                    source=source,
                ),
            ),
            db_path=db_path,
        )
    except (SeriesBatchWriteError, ValueError) as exc:
        log.warning({"event": "macro_series_upsert_failed", "error": str(exc)})
        return None
    conn = _open(db_path, expect_table="macro_series")
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT id FROM macro_series WHERE series_id = ? AND rate_date = ?",
            (series_id, rate_date.isoformat()),
        ).fetchone()
        return int(row["id"]) if row is not None else None
    finally:
        conn.close()


def upsert_series_values(
    values: tuple[SeriesValue, ...],
    *,
    db_path: Path | str | None = None,
) -> SeriesWriteReceipt:
    """Commit a validated batch in one short, value-change-aware transaction.

    Providers must finish all network work before calling this function. Exact
    replay does not issue an UPDATE, preserving both the row and its timestamp.
    Any database error rolls the whole batch back and is surfaced to the caller.
    """

    keys = [(item.series_id, item.rate_date) for item in values]
    if len(set(keys)) != len(keys):
        raise ValueError("macro batch contains duplicate natural keys")
    if not values:
        return SeriesWriteReceipt(inserted=0, updated=0, unchanged=0)

    conn = _open(db_path, expect_table="macro_series")
    if conn is None:
        raise SeriesBatchWriteError("macro_series table is unavailable")
    inserted = 0
    updated = 0
    unchanged = 0
    try:
        conn.execute("BEGIN IMMEDIATE")
        now = datetime.now(UTC).isoformat()
        for item in values:
            existing = conn.execute(
                """
                SELECT id,value,source FROM macro_series
                WHERE series_id = ? AND rate_date = ?
                """,
                (item.series_id, item.rate_date.isoformat()),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO macro_series(series_id,rate_date,value,source,created_at)
                    VALUES (?,?,?,?,?)
                    """,
                    (
                        item.series_id,
                        item.rate_date.isoformat(),
                        float(item.value),
                        item.source,
                        now,
                    ),
                )
                inserted += 1
                continue
            if (
                float(existing["value"]) == float(item.value)
                and str(existing["source"]) == item.source
            ):
                unchanged += 1
                continue
            conn.execute(
                "UPDATE macro_series SET value = ?, source = ? WHERE id = ?",
                (float(item.value), item.source, int(existing["id"])),
            )
            updated += 1
        conn.commit()
    except sqlite3.Error as exc:
        conn.rollback()
        raise SeriesBatchWriteError(str(exc)) from exc
    finally:
        conn.close()
    return SeriesWriteReceipt(inserted=inserted, updated=updated, unchanged=unchanged)


def fetch_series(
    *,
    series_id: str,
    lookback_days: int | None = None,
    db_path: Path | str | None = None,
) -> list[SeriesPoint]:
    """Return rows for one series_id, newest first. Optional lookback caps the window."""
    conn = _open(db_path, expect_table="macro_series")
    if conn is None:
        return []
    try:
        if lookback_days is not None and lookback_days > 0:
            rows = conn.execute(
                """
                SELECT rate_date, value, source FROM macro_series
                WHERE series_id = ? AND rate_date >= date('now', ?)
                ORDER BY rate_date DESC
                """,
                (series_id, f"-{int(lookback_days)} days"),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT rate_date, value, source FROM macro_series
                WHERE series_id = ?
                ORDER BY rate_date DESC
                """,
                (series_id,),
            ).fetchall()
        out: list[SeriesPoint] = []
        for r in rows:
            d = _parse_date(r["rate_date"])
            if d is None:
                continue
            out.append(SeriesPoint(rate_date=d, value=float(r["value"]), source=str(r["source"])))
        return out
    finally:
        conn.close()


def latest_series_value(*, series_id: str, db_path: Path | str | None = None) -> SeriesPoint | None:
    pts = fetch_series(series_id=series_id, lookback_days=None, db_path=db_path)
    return pts[0] if pts else None


def series_row_count(*, series_id: str, db_path: Path | str | None = None) -> int:
    conn = _open(db_path, expect_table="macro_series")
    if conn is None:
        return 0
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM macro_series WHERE series_id = ?", (series_id,)
        ).fetchone()
        return int(row["n"]) if row else 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# macro_sensitivities â€” write + read
# ---------------------------------------------------------------------------


def upsert_sensitivity(
    *,
    ticker: str,
    series_id: str,
    beta: float,
    lookback_window_days: int,
    r_squared: float | None = None,
    n_obs: int | None = None,
    db_path: Path | str | None = None,
) -> int | None:
    """Insert or replace the (ticker, series_id, lookback) sensitivity row.

    ``n_obs`` (migration 0184) persists the regression's observation count so
    the read-side quality floor can distinguish a thin fit from a real one;
    silently ignored on a pre-0184 schema (the write must not break old data
    dirs)."""
    if series_id in RATE_SERIES_IDS:
        raise ValueError(
            "Rate estimates require persist_rate_sensitivity with reconstructable inputs"
        )
    conn = _open(db_path, expect_table="macro_sensitivities")
    if conn is None:
        return None
    try:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(macro_sensitivities)")}
        has_n = "n_obs" in cols
        now = datetime.now(UTC).isoformat()
        existing = conn.execute(
            """
            SELECT id FROM macro_sensitivities
            WHERE ticker = ? AND series_id = ? AND lookback_window_days = ?
            """,
            (ticker.upper(), series_id, int(lookback_window_days)),
        ).fetchone()
        if existing is not None:
            if has_n:
                conn.execute(
                    "UPDATE macro_sensitivities "
                    "SET beta = ?, r_squared = ?, n_obs = ?, computed_at = ? WHERE id = ?",
                    (float(beta), r_squared, n_obs, now, int(existing["id"])),
                )
            else:
                conn.execute(
                    "UPDATE macro_sensitivities "
                    "SET beta = ?, r_squared = ?, computed_at = ? WHERE id = ?",
                    (float(beta), r_squared, now, int(existing["id"])),
                )
            conn.commit()
            return int(existing["id"])
        n_cols = ", n_obs" if has_n else ""
        n_vals = ", ?" if has_n else ""
        params: list[object] = [
            ticker.upper(),
            series_id,
            float(beta),
            r_squared,
            int(lookback_window_days),
            now,
        ]
        if has_n:
            params.append(n_obs)
        cur = conn.execute(
            "INSERT INTO macro_sensitivities("
            f"ticker, series_id, beta, r_squared, lookback_window_days, computed_at{n_cols}"
            f") VALUES (?, ?, ?, ?, ?, ?{n_vals})",
            params,
        )
        conn.commit()
        return int(cur.lastrowid or 0)
    except sqlite3.Error as exc:
        log.warning({"event": "macro_sensitivity_upsert_failed", "error": str(exc)})
        return None
    finally:
        conn.close()


def fetch_sensitivities(
    *,
    ticker: str,
    lookback_window_days: int | None = None,
    db_path: Path | str | None = None,
    conn: sqlite3.Connection | None = None,
) -> list[Sensitivity]:
    db_conn = conn if conn is not None else _open(db_path, expect_table="macro_sensitivities")
    if db_conn is None:
        return []
    original_factory = db_conn.row_factory
    db_conn.row_factory = sqlite3.Row
    try:
        if lookback_window_days is not None:
            rows = db_conn.execute(
                """
                SELECT * FROM macro_sensitivities
                WHERE ticker = ? AND lookback_window_days = ?
                ORDER BY series_id
                """,
                (ticker.upper(), int(lookback_window_days)),
            ).fetchall()
        else:
            rows = db_conn.execute(
                """
                SELECT * FROM macro_sensitivities
                WHERE ticker = ?
                ORDER BY series_id, lookback_window_days
                """,
                (ticker.upper(),),
            ).fetchall()
        out: list[Sensitivity] = []
        for r in rows:
            if str(r["series_id"]) in RATE_SERIES_IDS:
                continue  # Retained unversioned rate history is never admitted.
            ca = r["computed_at"]
            ca_dt = datetime.fromisoformat(str(ca)) if ca is not None else datetime.now(UTC)
            out.append(
                Sensitivity(
                    id=int(r["id"]),
                    ticker=str(r["ticker"]),
                    series_id=str(r["series_id"]),
                    beta=float(r["beta"]),
                    r_squared=float(r["r_squared"]) if r["r_squared"] is not None else None,
                    lookback_window_days=int(r["lookback_window_days"]),
                    computed_at=ca_dt,
                    # sqlite3.Row is a SEQUENCE: bare `in` tests VALUES, so the
                    # column-presence probe genuinely needs .keys() here.
                    n_obs=(
                        int(r["n_obs"])
                        if "n_obs" in set(r.keys()) and r["n_obs"] is not None
                        else None
                    ),
                )
            )
        out.extend(_read_rate_estimates(db_conn, ticker, lookback_window_days))
        return out
    finally:
        if conn is None:
            db_conn.close()
        else:
            db_conn.row_factory = original_factory


# ---------------------------------------------------------------------------
# Sensitivity math â€” pure, testable
# ---------------------------------------------------------------------------


SENSITIVITY_METRIC_VERSION = "v2_rate_diff"
RATE_SERIES_IDS = frozenset({"us_10y", "fed_funds", "us_2y", "us_30y", "tips_10y", "hy_oas"})
# Existing allocation macro-series freshness policy; shared by all rate readers.
SENSITIVITY_MAX_AGE_DAYS = 45


def _read_rate_estimates(
    conn: sqlite3.Connection, ticker: str, lookback: int | None
) -> list[Sensitivity]:
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='macro_sensitivity_estimates'"
    ).fetchone():
        return []
    rows = conn.execute(
        "SELECT * FROM macro_sensitivity_estimates WHERE ticker=? ORDER BY source_as_of DESC, id DESC",
        (ticker.upper(),),
    ).fetchall()
    out: list[Sensitivity] = []
    seen: set[tuple[str, int]] = set()
    for row in rows:
        key = (str(row["series_id"]), int(row["lookback_window_days"]))
        if key in seen or (lookback is not None and key[1] != lookback):
            continue
        seen.add(key)
        age = (date.today() - date.fromisoformat(str(row["source_as_of"])[:10])).days
        if not 0 <= age <= SENSITIVITY_MAX_AGE_DAYS:
            continue
        if (
            row["metric_version"] != SENSITIVITY_METRIC_VERSION
            or row["shock_unit"] != "percentage_point"
            or row["return_unit"] != "log_return"
        ):
            continue
        out.append(
            Sensitivity(
                id=int(row["id"]),
                ticker=str(row["ticker"]),
                series_id=key[0],
                beta=float(row["beta"]),
                r_squared=float(row["r_squared"]),
                lookback_window_days=key[1],
                computed_at=datetime.fromisoformat(str(row["computed_at"])),
                n_obs=int(row["n_obs"]),
                metric_version=str(row["metric_version"]),
                shock_unit=str(row["shock_unit"]),
                return_unit=str(row["return_unit"]),
                input_sha=str(row["input_sha"]),
                source_as_of=str(row["source_as_of"]),
            )
        )
    return out


def persist_rate_sensitivity(
    *,
    ticker: str,
    series_id: str,
    ticker_prices: list[tuple[date, float]],
    series_points: list[tuple[date, float]],
    lookback_days: int = 252,
    db_path: Path | str | None = None,
) -> int | None:
    """Compute and append a reconstructable estimate; never reinterpret old rows."""
    if series_id not in RATE_SERIES_IDS:
        raise ValueError("Not a supported rate series")
    if any(not math.isfinite(v) for _, v in [*ticker_prices, *series_points]):
        raise ValueError("Rate estimate inputs must be finite")
    prices = sorted(ticker_prices)
    rates = sorted(series_points)
    result = compute_sensitivities(
        ticker_prices=prices, series_lookups={series_id: rates}, lookback_days=lookback_days
    ).get(series_id)
    if result is None:
        return None
    beta, r_squared, n_obs = result
    payload = json.dumps(
        {
            "metric_version": SENSITIVITY_METRIC_VERSION,
            "shock_unit": "percentage_point",
            "return_unit": "log_return",
            "ticker": ticker.upper(),
            "series_id": series_id,
            "lookback_days": lookback_days,
            "ticker_prices": [(d.isoformat(), v) for d, v in prices],
            "series_points": [(d.isoformat(), v) for d, v in rates],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    input_sha = hashlib.sha256(payload.encode()).hexdigest()
    source_as_of = min(prices[-1][0], rates[-1][0]).isoformat()
    conn = _open(db_path, expect_table="macro_sensitivity_estimates")
    if conn is None:
        return None
    try:
        conn.execute(
            """INSERT INTO macro_sensitivity_estimates
            (ticker,series_id,metric_version,shock_unit,return_unit,beta,r_squared,n_obs,
             lookback_window_days,input_sha,inputs_json,source_as_of,computed_at)
            VALUES (?,?,?,'percentage_point','log_return',?,?,?,?,?,?,?,?)
            ON CONFLICT(ticker,series_id,lookback_window_days,metric_version,input_sha) DO NOTHING""",
            (
                ticker.upper(),
                series_id,
                SENSITIVITY_METRIC_VERSION,
                beta,
                r_squared,
                n_obs,
                lookback_days,
                input_sha,
                payload,
                source_as_of,
                datetime.now(UTC).isoformat(),
            ),
        )
        row = conn.execute(
            "SELECT id FROM macro_sensitivity_estimates WHERE ticker=? AND series_id=? AND lookback_window_days=? AND metric_version=? AND input_sha=?",
            (ticker.upper(), series_id, lookback_days, SENSITIVITY_METRIC_VERSION, input_sha),
        ).fetchone()
        conn.commit()
        return int(row[0]) if row else None
    finally:
        conn.close()


def rate_shock_log_return(estimate: Sensitivity, *, basis_points: float) -> float:
    """Signed first-order log return under a declared basis-point rate shock."""
    if (
        estimate.series_id not in RATE_SERIES_IDS
        or estimate.metric_version != SENSITIVITY_METRIC_VERSION
        or estimate.shock_unit != "percentage_point"
    ):
        raise ValueError("Unversioned or incompatible rate sensitivity")
    return estimate.beta * basis_points / 100.0


def _weekly_returns(
    points: list[tuple[date, float]],
    *,
    is_rate_diff: bool = False,
) -> list[tuple[date, float]]:
    """Down-sample a sorted-by-date list to weekly closes (Friday-anchored
    via ISO week), then compute log returns (for price/index/commodity series)
    or declared first differences in percentage points (for yield/rate series).
    Returns [(week_end_date, ret), ...] in chronological order. Skips weeks
    where the prior week is missing.

    Input must be sorted ascending by date. Filters non-positive values
    when log-returns are used (an FX rate of 0 would blow up the log)."""
    if len(points) < 3:
        return []
    # Bucket by ISO (year, week) — keep the latest in-bucket observation.
    last_per_week: dict[tuple[int, int], tuple[date, float]] = {}
    for d, v in points:
        if not is_rate_diff and v <= 0:
            continue
        iso = d.isocalendar()
        key = (iso.year, iso.week)
        existing = last_per_week.get(key)
        if existing is None or d > existing[0]:
            last_per_week[key] = (d, v)
    weekly = sorted(last_per_week.values(), key=lambda t: t[0])
    if len(weekly) < 2:
        return []
    import math

    out: list[tuple[date, float]] = []
    for i in range(1, len(weekly)):
        prev_v = weekly[i - 1][1]
        cur_v = weekly[i][1]
        if is_rate_diff:
            # First difference in rate percentage points (PRD §7.1, BHA-48)
            # e.g. 4.25% - 4.00% = +0.25 percentage points
            out.append((weekly[i][0], cur_v - prev_v))
        else:
            if prev_v <= 0 or cur_v <= 0:
                continue
            out.append((weekly[i][0], math.log(cur_v / prev_v)))
    return out


def _ols_beta(xs: list[float], ys: list[float]) -> tuple[float, float, int]:
    """Simple OLS regression of y on x. Returns (beta, r_squared, n).

    Two-by-two arithmetic; no numpy. Returns (0.0, 0.0, 0) when the design
    is degenerate (n < 2 or x has zero variance)."""
    n = min(len(xs), len(ys))
    if n < 2:
        return 0.0, 0.0, 0
    mean_x = sum(xs[:n]) / n
    mean_y = sum(ys[:n]) / n
    var_x = sum((xs[i] - mean_x) ** 2 for i in range(n))
    var_y = sum((ys[i] - mean_y) ** 2 for i in range(n))
    cov_xy = sum((xs[i] - mean_x) * (ys[i] - mean_y) for i in range(n))
    if var_x <= 0:
        return 0.0, 0.0, n
    beta = cov_xy / var_x
    if var_y <= 0:
        return beta, 0.0, n
    # r^2 = (cov_xy)^2 / (var_x * var_y)
    r_squared = (cov_xy * cov_xy) / (var_x * var_y)
    # Clamp floating-noise overshoots — r^2 is mathematically in [0, 1].
    if r_squared < 0.0:
        r_squared = 0.0
    elif r_squared > 1.0:
        r_squared = 1.0
    return beta, r_squared, n


def compute_sensitivities(
    *,
    ticker_prices: list[tuple[date, float]],
    series_lookups: dict[str, list[tuple[date, float]]],
    lookback_days: int = 252,
    min_observations: int = 12,
) -> dict[str, tuple[float, float, int]]:
    """Regress weekly log-returns of `ticker_prices` against each macro series.

    Inputs are date-sorted ascending. Output: per series_id -> (beta, r^2, n_obs).
    Series with too few overlapping weeks (< min_observations) are SKIPPED rather
    than returned with junk numbers.

    For rate series (e.g. us_10y, fed_funds), transforms yields using declared
    first differences in percentage points (PRD §7.1, BHA-48) so beta represents
    expected log return per +1.0 percentage point (+100 bps) yield change.

    The lookback_days cap is applied to the input window (latest N days),
    not the regression — this lets the caller pass historical archives and
    have the math automatically use a recent window."""
    if not ticker_prices:
        return {}
    # Apply lookback to the latest N days of the ticker price series.
    if lookback_days and lookback_days > 0:
        latest = ticker_prices[-1][0]
        from datetime import timedelta

        cutoff = latest - timedelta(days=lookback_days)
        ticker_prices = [pt for pt in ticker_prices if pt[0] >= cutoff]

    tkr_weekly = _weekly_returns(ticker_prices, is_rate_diff=False)
    if len(tkr_weekly) < min_observations:
        return {}
    tkr_by_week: dict[tuple[int, int], float] = {}
    for d, r in tkr_weekly:
        iso = d.isocalendar()
        tkr_by_week[(iso.year, iso.week)] = r

    out: dict[str, tuple[float, float, int]] = {}
    for series_id, raw in series_lookups.items():
        if not raw:
            continue
        if lookback_days and lookback_days > 0:
            from datetime import timedelta

            latest = ticker_prices[-1][0] if ticker_prices else raw[-1][0]
            cutoff = latest - timedelta(days=lookback_days)
            series = [pt for pt in raw if pt[0] >= cutoff]
        else:
            series = list(raw)

        # Check if series is a rate yield requiring first differences
        is_rate = series_id in ("us_10y", "fed_funds")
        try:
            from macro_series import REGISTRY as MACRO_REGISTRY

            spec = MACRO_REGISTRY.get(series_id)
            if spec is not None and (spec.category == "rates" or spec.units == "pct"):
                is_rate = True
        except ImportError:
            pass

        ser_weekly = _weekly_returns(series, is_rate_diff=is_rate)
        if len(ser_weekly) < min_observations:
            continue
        ser_by_week = {(d.isocalendar().year, d.isocalendar().week): r for d, r in ser_weekly}
        # Match on overlapping weeks.
        common = sorted(set(tkr_by_week) & set(ser_by_week))
        if len(common) < min_observations:
            continue
        xs = [ser_by_week[k] for k in common]  # macro = x
        ys = [tkr_by_week[k] for k in common]  # ticker = y
        beta, r_sq, n = _ols_beta(xs, ys)
        if n < min_observations:
            continue
        out[series_id] = (beta, r_sq, n)
    return out
