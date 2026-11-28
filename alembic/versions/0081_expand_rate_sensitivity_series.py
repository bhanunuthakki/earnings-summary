"""Expand macro_sensitivity_estimates allowed series_id values to cover 2Y, 30Y, TIPS, and HY OAS."""

from __future__ import annotations

from alembic import op

revision = "0081_expand_rate_sensitivity_series"
down_revision = "0080_retire_unused_ask_audit_search_fact_archive_population_tables"
branch_labels = None
depends_on = None

_ALLOWED_EXPANDED = "('us_10y','fed_funds','us_2y','us_30y','tips_10y','hy_oas')"
_ALLOWED_ORIGINAL = "('us_10y','fed_funds')"


def _rebuild_table(allowed_in: str) -> None:
    op.execute("DROP TRIGGER IF EXISTS macro_sensitivity_estimates_no_update")
    op.execute("DROP TRIGGER IF EXISTS macro_sensitivity_estimates_no_delete")
    op.execute(f"""
        CREATE TABLE macro_sensitivity_estimates_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker TEXT NOT NULL CHECK(ticker=UPPER(ticker)),
            series_id TEXT NOT NULL CHECK(series_id IN {allowed_in}),
            metric_version TEXT NOT NULL CHECK(metric_version='v2_rate_diff'),
            shock_unit TEXT NOT NULL CHECK(shock_unit='percentage_point'),
            return_unit TEXT NOT NULL CHECK(return_unit='log_return'),
            beta REAL NOT NULL,
            r_squared REAL NOT NULL CHECK(r_squared BETWEEN 0 AND 1),
            n_obs INTEGER NOT NULL CHECK(n_obs >= 12),
            lookback_window_days INTEGER NOT NULL CHECK(lookback_window_days > 0),
            input_sha TEXT NOT NULL CHECK(length(input_sha)=64),
            inputs_json TEXT NOT NULL CHECK(json_valid(inputs_json)),
            source_as_of TEXT NOT NULL,
            computed_at TEXT NOT NULL,
            UNIQUE(ticker,series_id,lookback_window_days,metric_version,input_sha)
        )
    """)
    op.execute("""
        INSERT INTO macro_sensitivity_estimates_new (
            id, ticker, series_id, metric_version, shock_unit, return_unit,
            beta, r_squared, n_obs, lookback_window_days, input_sha,
            inputs_json, source_as_of, computed_at
        )
        SELECT
            id, ticker, series_id, metric_version, shock_unit, return_unit,
            beta, r_squared, n_obs, lookback_window_days, input_sha,
            inputs_json, source_as_of, computed_at
        FROM macro_sensitivity_estimates
    """)
    op.execute("DROP TABLE macro_sensitivity_estimates")
    op.execute("ALTER TABLE macro_sensitivity_estimates_new RENAME TO macro_sensitivity_estimates")
    op.execute("""CREATE TRIGGER macro_sensitivity_estimates_no_update
        BEFORE UPDATE ON macro_sensitivity_estimates BEGIN
        SELECT RAISE(ABORT,'rate estimates are immutable'); END""")
    op.execute("""CREATE TRIGGER macro_sensitivity_estimates_no_delete
        BEFORE DELETE ON macro_sensitivity_estimates BEGIN
        SELECT RAISE(ABORT,'rate estimates are immutable'); END""")


def upgrade() -> None:
    _rebuild_table(_ALLOWED_EXPANDED)


def downgrade() -> None:
    if (
        op.get_bind()
        .exec_driver_sql(
            "SELECT 1 FROM macro_sensitivity_estimates WHERE series_id NOT IN ('us_10y','fed_funds') LIMIT 1"
        )
        .fetchone()
    ):
        raise RuntimeError(
            "Expanded rate/credit sensitivity history must be preserved; restore a verified backup to roll back"
        )
    _rebuild_table(_ALLOWED_ORIGINAL)
