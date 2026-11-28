"""Acquire macro series without bypassing provider governance.

Yahoo and approved authoritative candidates are timeout bounded. FMP candidates
are deliberately disabled until macro work is admitted by the shared FMP
circuit/budget/recovery service; this job never calls FMP directly. All values
are validated in memory and then committed in one short, value-change-aware
transaction.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import queue
import re
import sqlite3
import sys
import threading
import time
from calendar import monthrange
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
SRC_DIR = PROJECT_ROOT / "src"
sys.path.insert(0, str(SRC_DIR))

from log_redact import redact  # noqa: E402
from macro_series import REGISTRY, MacroObservation, ProviderSpec, SeriesSpec  # noqa: E402
from macro_store import (  # noqa: E402
    SeriesBatchWriteError,
    SeriesValue,
    SeriesWriteReceipt,
    latest_series_value,
    upsert_series_value,
    upsert_series_values,
)
from net.client import DEFAULT_FMP_BASE_URL  # noqa: E402
from sources import registry as source_calls  # noqa: E402
from sqlite_runtime import SQLiteConnectionRole, connect_sqlite  # noqa: E402


class AttemptOutcome(StrEnum):
    OK = "ok"
    EMPTY = "empty"
    TIMEOUT = "timeout"
    ERROR = "error"
    DISABLED = "disabled"


class SeriesAvailability(StrEnum):
    FRESH = "fresh"
    CACHED_DEGRADED = "cached_degraded"
    UNAVAILABLE = "unavailable"


class RefreshStatus(StrEnum):
    FRESH = "fresh"
    CACHED_DEGRADED = "cached_degraded"
    PARTIAL = "partial"
    FAILED = "failed"


class _ReceiptModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ProviderAttempt(_ReceiptModel):
    source: str
    provider: str
    outcome: AttemptOutcome
    reason: str | None = None
    latency_ms: int | None = None
    rows: int = 0


class SeriesReceipt(_ReceiptModel):
    series_id: str
    availability: SeriesAvailability
    rows_acquired: int
    cached_through: date | None = None
    cache_age_days: int | None = None
    attempts: tuple[ProviderAttempt, ...]


class WriteReceipt(_ReceiptModel):
    inserted: int
    updated: int
    unchanged: int


class MacroRefreshReceipt(_ReceiptModel):
    status: RefreshStatus
    compute_eligible: bool
    series: tuple[SeriesReceipt, ...]
    write: WriteReceipt
    store_error: str | None = None


class _NyFedEffrRow(_ReceiptModel):
    effective_date: date = Field(alias="effectiveDate")
    rate_type: Literal["EFFR"] = Field(alias="type")
    percent_rate: float = Field(alias="percentRate", gt=0)
    percent_percentile_1: float | None = Field(default=None, alias="percentPercentile1")
    percent_percentile_25: float | None = Field(default=None, alias="percentPercentile25")
    percent_percentile_75: float | None = Field(default=None, alias="percentPercentile75")
    percent_percentile_99: float | None = Field(default=None, alias="percentPercentile99")
    target_rate_from: float | None = Field(default=None, alias="targetRateFrom")
    target_rate_to: float | None = Field(default=None, alias="targetRateTo")
    revision_indicator: str | None = Field(default=None, alias="revisionIndicator")

    @field_validator("effective_date", mode="before")
    @classmethod
    def _exact_business_date(cls, value: object) -> date:
        if not isinstance(value, str) or len(value) != 10:
            raise ValueError("effectiveDate must be an exact YYYY-MM-DD string")
        try:
            parsed = date.fromisoformat(value)
        except ValueError:
            raise ValueError("effectiveDate must be an exact YYYY-MM-DD string") from None
        if parsed.isoformat() != value:
            raise ValueError("effectiveDate must be an exact YYYY-MM-DD string")
        if not _is_nyfed_business_date(parsed):
            raise ValueError("effectiveDate must be a business date")
        return parsed

    @field_validator(
        "percent_rate",
        "percent_percentile_1",
        "percent_percentile_25",
        "percent_percentile_75",
        "percent_percentile_99",
        "target_rate_from",
        "target_rate_to",
        mode="before",
    )
    @classmethod
    def _exact_finite_json_number(cls, value: object) -> float | None:
        if value is None:
            return None
        if type(value) not in {int, float}:
            raise ValueError("rate field must be a JSON number")
        parsed = float(cast("int | float", value))
        if not math.isfinite(parsed):
            raise ValueError("rate field must be finite")
        return parsed


class _NyFedEffrPayload(_ReceiptModel):
    ref_rates: tuple[_NyFedEffrRow, ...] = Field(alias="refRates")


class MacroProviderFetchError(RuntimeError):
    """A provider request failed without exposing untrusted exception details."""


YFinanceLoader = Callable[..., list[tuple[date, float]]]
FredCsvLoader = Callable[..., list[tuple[date, float]]]
MacroProviderLoader = Callable[..., tuple[MacroObservation, ...]]
DEFAULT_TIMEOUT_SECONDS = 10.0
MAX_CACHED_AGE_DAYS = 45
MAX_PROVIDER_RESPONSE_BYTES = 2_000_000
FMP_STABLE = DEFAULT_FMP_BASE_URL
_FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
_FRED_ID_RE = re.compile(r"^[A-Z0-9_]{2,32}$")
_NONPOSITIVE_ALLOWED_SERIES = frozenset({"tips_10y"})
_NYFED_EFFR_PROVIDER = ProviderSpec(
    kind="nyfed_effr",
    path="https://markets.newyorkfed.org/api/rates/unsecured/effr/search.json",
    params={"type": "rate"},
    date_key="effectiveDate",
    value_key="percentRate",
    source="new_york_fed",
)


def _nth_weekday(year: int, month: int, weekday: int, occurrence: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (occurrence - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    last = date(year, month, monthrange(year, month)[1])
    return last - timedelta(days=(last.weekday() - weekday) % 7)


@lru_cache(maxsize=32)
def _nyfed_holidays(year: int) -> frozenset[date]:
    """Standard New York Fed closures, including Sunday-Monday observance."""
    fixed = {
        date(year, 1, 1),
        date(year, 7, 4),
        date(year, 11, 11),
        date(year, 12, 25),
    }
    if year >= 2021:
        fixed.add(date(year, 6, 19))
    holidays = {
        _nth_weekday(year, 1, 0, 3),
        _nth_weekday(year, 2, 0, 3),
        _last_weekday(year, 5, 0),
        _nth_weekday(year, 9, 0, 1),
        _nth_weekday(year, 10, 0, 2),
        _nth_weekday(year, 11, 3, 4),
        *fixed,
    }
    holidays.update(day + timedelta(days=1) for day in fixed if day.weekday() == 6)
    return frozenset(holidays)


def _is_nyfed_business_date(value: date) -> bool:
    """Apply NY Fed closures without observing Saturday holidays on Friday."""
    return value.weekday() < 5 and value not in _nyfed_holidays(value.year)


def _resolve_url(provider: ProviderSpec) -> str:
    """Compatibility resolver; URL construction does not authorize a call."""
    if provider.path.startswith(("http://", "https://")):
        return provider.path
    return f"{FMP_STABLE}/{provider.path}"


def _fetch_json(provider: ProviderSpec, *, sleep_seconds: float = 0.0) -> None:
    """Fail-closed compatibility seam: macro FMP calls belong to recovery."""
    del provider, sleep_seconds


def _extract_rows(payload: object, provider: ProviderSpec) -> list[dict[str, Any]]:
    if provider.row_field and isinstance(payload, dict):
        inner = cast("dict[str, object]", payload).get(provider.row_field)
        if not isinstance(inner, list):
            return []
        typed_inner = cast("list[object]", inner)
        return [cast("dict[str, Any]", item) for item in typed_inner if isinstance(item, dict)]
    if isinstance(payload, list):
        typed_payload = cast("list[object]", payload)
        return [cast("dict[str, Any]", item) for item in typed_payload if isinstance(item, dict)]
    return []


def _yfinance_rows(provider: ProviderSpec, *, dry_run: bool, series_id: str) -> int:
    """Legacy focused-test seam; production uses the bounded batch path."""
    from factor_proxies import fetch_proxy_series

    rows = fetch_proxy_series(provider.path)
    if dry_run:
        return len(rows)
    return sum(
        upsert_series_value(
            series_id=series_id,
            rate_date=rate_date,
            value=value * provider.scale,
            source=provider.source,
        )
        is not None
        for rate_date, value in rows
    )


def _populate_one_series(series: Any, *, dry_run: bool, sleep_seconds: float) -> int:
    """Legacy parser-test seam; production routes through :func:`refresh_series`."""
    for provider in series.providers:
        if provider.kind == "fred_csv":
            continue
        if provider.kind == "yfinance":
            count = _yfinance_rows(provider, dry_run=dry_run, series_id=series.series_id)
            if count:
                return count
            continue
        payload = _fetch_json(provider, sleep_seconds=sleep_seconds)
        rows = _extract_rows(payload, provider)
        valid = [
            row
            for row in rows
            if isinstance(row.get(provider.date_key), str)
            and isinstance(row.get(provider.value_key), (int, float))
        ]
        if valid and dry_run:
            return len(valid)
    return 0


def _sync_db_path(repo_root: Path) -> Path:
    """Re-point repository DB helpers at a caller-selected root."""
    import db

    db.PROJECT_ROOT = str(repo_root)
    db.DATA_DIR = str(repo_root / "data")
    db.DB_PATH = str(repo_root / "data" / "portfolio.db")
    db.FMP_DIR = str(repo_root / "data" / "historical" / "fmp")
    path = repo_root / "data" / "portfolio.db"
    source_calls.set_db_path(path)
    return path


def _default_yfinance_loader(symbol: str, *, timeout_seconds: float) -> list[tuple[date, float]]:
    import importlib

    yf = importlib.import_module("yfinance")

    history = (
        cast("Any", yf)
        .Ticker(symbol)
        .history(
            period="2y",
            interval="1d",
            auto_adjust=True,
            timeout=timeout_seconds,
        )
    )
    stamps: list[Any] = history.index.tolist()
    closes: list[Any] = history["Close"].tolist()
    rows: list[tuple[date, float]] = []
    for stamp, close in zip(stamps, closes, strict=False):
        raw_date = stamp.date() if hasattr(stamp, "date") else date.fromisoformat(str(stamp)[:10])
        if isinstance(raw_date, datetime):
            raw_date = raw_date.date()
        rows.append((raw_date, float(close)))
    return rows


def _parse_nyfed_effr_payload(
    payload: object,
    *,
    series: SeriesSpec,
    observed_at: datetime,
    start_date: date,
    end_date: date,
) -> tuple[MacroObservation, ...]:
    """Validate the New York Fed response into the common macro observation schema."""

    if observed_at.tzinfo is None or observed_at.utcoffset() is None:
        raise ValueError("observed_at must be timezone-aware")
    observed_at = observed_at.astimezone(UTC)
    if start_date > end_date:
        raise ValueError("requested date range is inverted")
    parsed = _NyFedEffrPayload.model_validate(payload)
    by_date: dict[date, MacroObservation] = {}
    for row in parsed.ref_rates:
        if not start_date <= row.effective_date <= end_date:
            raise ValueError("New York Fed returned a date outside the requested range")
        point = MacroObservation(
            series_id=series.series_id,
            effective_date=row.effective_date,
            observed_at=observed_at,
            value=row.percent_rate,
            units=series.units,
            currency=None,
            source="new_york_fed",
        )
        prior = by_date.get(point.effective_date)
        if prior is not None and prior.value != point.value:
            raise ValueError("New York Fed returned conflicting EFFR dates")
        by_date[point.effective_date] = point
    return tuple(by_date[key] for key in sorted(by_date))


def _default_nyfed_effr_loader(
    series: SeriesSpec,
    provider: ProviderSpec,
    *,
    observed_at: datetime,
    start_date: date,
    end_date: date,
    timeout_seconds: float,
) -> tuple[MacroObservation, ...]:
    """Fetch EFFR from its primary administrator with a bounded response."""

    query = {
        **provider.params,
        "startDate": start_date.isoformat(),
        "endDate": end_date.isoformat(),
    }
    parsed_endpoint = urlsplit(provider.path)
    if (
        parsed_endpoint.scheme != "https"
        or parsed_endpoint.netloc != "markets.newyorkfed.org"
        or parsed_endpoint.path != "/api/rates/unsecured/effr/search.json"
        or parsed_endpoint.query
        or parsed_endpoint.fragment
    ):
        raise MacroProviderFetchError("New York Fed EFFR endpoint is not the approved HTTPS URL")
    request = Request(
        f"{provider.path}?{urlencode(query)}",
        headers={
            "Accept": "application/json",
            "User-Agent": "earnings-summary-macro/1.0",
        },
    )
    try:
        # The exact HTTPS origin and path are validated immediately above.
        with urlopen(request, timeout=timeout_seconds) as response:  # nosec B310
            raw = response.read(MAX_PROVIDER_RESPONSE_BYTES + 1)
    except (HTTPError, URLError, OSError, TimeoutError) as exc:
        raise MacroProviderFetchError(f"New York Fed EFFR request failed: {redact(exc)}") from None
    if len(raw) > MAX_PROVIDER_RESPONSE_BYTES:
        raise MacroProviderFetchError("New York Fed EFFR response exceeded the size limit")
    try:
        payload = json.loads(raw)
        return _parse_nyfed_effr_payload(
            payload,
            series=series,
            observed_at=observed_at,
            start_date=start_date,
            end_date=end_date,
        )
    except (json.JSONDecodeError, ValidationError, ValueError) as exc:
        raise MacroProviderFetchError(
            f"New York Fed EFFR response failed validation: {redact(exc)}"
        ) from None


def _parse_fred_csv(raw_text: str) -> list[tuple[date, float]]:
    """Parse FRED's two-column CSV (`DATE,<SERIES>` or `observation_date,<SERIES>`)."""
    reader = csv.reader(io.StringIO(raw_text))
    header = next(reader, None)
    if header is None or len(header) < 2:
        raise ValueError("FRED CSV response missing header")
    out: list[tuple[date, float]] = []
    for row in reader:
        if len(row) < 2:
            continue
        raw_date = row[0].strip()
        raw_val = row[1].strip()
        if not raw_date or not raw_val or raw_val == ".":
            continue
        parsed_date = date.fromisoformat(raw_date[:10])
        parsed_val = float(raw_val)
        if not math.isfinite(parsed_val):
            continue
        out.append((parsed_date, parsed_val))
    return out


def _default_fred_csv_loader(
    series_code: str, *, timeout_seconds: float
) -> list[tuple[date, float]]:
    """Fetch one FRED public CSV series with strict URL and size bounds."""
    if not _FRED_ID_RE.match(series_code):
        raise MacroProviderFetchError(f"Invalid FRED series code: {series_code!r}")
    url = f"{_FRED_CSV_URL}?{urlencode({'id': series_code})}"
    parsed_endpoint = urlsplit(url)
    if (
        parsed_endpoint.scheme != "https"
        or parsed_endpoint.netloc != "fred.stlouisfed.org"
        or parsed_endpoint.path != "/graph/fredgraph.csv"
    ):
        raise MacroProviderFetchError("FRED CSV endpoint is not the approved HTTPS URL")
    request = Request(
        url,
        headers={
            "Accept": "text/csv,text/plain",
            "User-Agent": "earnings-summary-macro/1.0",
        },
    )
    try:
        # Exact HTTPS origin and path validated immediately above.
        with urlopen(request, timeout=timeout_seconds) as response:  # nosec B310
            raw = response.read(MAX_PROVIDER_RESPONSE_BYTES + 1)
    except (HTTPError, URLError, OSError, TimeoutError) as exc:
        raise MacroProviderFetchError(f"FRED CSV request failed: {redact(exc)}") from None
    if len(raw) > MAX_PROVIDER_RESPONSE_BYTES:
        raise MacroProviderFetchError("FRED CSV response exceeded the size limit")
    try:
        rows = _parse_fred_csv(raw.decode("utf-8", errors="replace"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise MacroProviderFetchError(f"FRED CSV validation failed: {redact(exc)}") from None
    # Keep ~2y window matching yfinance loader so storage stays compact.
    if len(rows) > 600:
        rows = rows[-600:]
    return rows


def _bounded_series_call(
    loader: Callable[..., list[tuple[date, float]]],
    symbol: str,
    *,
    timeout_seconds: float,
    thread_prefix: str,
) -> tuple[AttemptOutcome, list[tuple[date, float]], int, str | None]:
    result: queue.Queue[tuple[bool, object]] = queue.Queue(maxsize=1)

    def invoke() -> None:
        try:
            result.put((True, loader(symbol, timeout_seconds=timeout_seconds)))
        except Exception as exc:  # provider boundary: converted to typed receipt
            result.put((False, exc))

    started = time.monotonic()
    worker = threading.Thread(target=invoke, daemon=True, name=f"{thread_prefix}-{symbol}")
    worker.start()
    worker.join(timeout_seconds)
    latency_ms = int((time.monotonic() - started) * 1000)
    if worker.is_alive():
        return AttemptOutcome.TIMEOUT, [], latency_ms, "timeout"
    ok, payload = result.get_nowait()
    if not ok:
        return AttemptOutcome.ERROR, [], latency_ms, type(cast("Exception", payload)).__name__
    rows = cast("list[tuple[date, float]]", payload)
    return (AttemptOutcome.OK if rows else AttemptOutcome.EMPTY), rows, latency_ms, None


def _bounded_yfinance_call(
    loader: YFinanceLoader,
    symbol: str,
    *,
    timeout_seconds: float,
) -> tuple[AttemptOutcome, list[tuple[date, float]], int, str | None]:
    return _bounded_series_call(
        loader, symbol, timeout_seconds=timeout_seconds, thread_prefix="macro-yf"
    )


def _bounded_provider_call(
    loader: MacroProviderLoader,
    series: SeriesSpec,
    provider: ProviderSpec,
    *,
    observed_at: datetime,
    start_date: date,
    end_date: date,
    timeout_seconds: float,
) -> tuple[AttemptOutcome, tuple[MacroObservation, ...], int, str | None]:
    result: queue.Queue[tuple[bool, object]] = queue.Queue(maxsize=1)

    def invoke() -> None:
        try:
            result.put(
                (
                    True,
                    loader(
                        series,
                        provider,
                        observed_at=observed_at,
                        start_date=start_date,
                        end_date=end_date,
                        timeout_seconds=timeout_seconds,
                    ),
                )
            )
        except Exception as exc:  # provider boundary: converted to typed receipt
            result.put((False, exc))

    started = time.monotonic()
    worker = threading.Thread(
        target=invoke,
        daemon=True,
        name=f"macro-provider-{provider.kind}",
    )
    worker.start()
    worker.join(timeout_seconds)
    latency_ms = int((time.monotonic() - started) * 1000)
    if worker.is_alive():
        return AttemptOutcome.TIMEOUT, (), latency_ms, "timeout"
    ok, payload = result.get_nowait()
    if not ok:
        return AttemptOutcome.ERROR, (), latency_ms, type(cast("Exception", payload)).__name__
    rows = cast("tuple[MacroObservation, ...]", payload)
    return (AttemptOutcome.OK if rows else AttemptOutcome.EMPTY), rows, latency_ms, None


def _validate_rows(
    rows: list[tuple[date, float]],
    provider: ProviderSpec,
    *,
    today: date,
    allow_nonpositive: bool = False,
) -> tuple[SeriesValue, ...]:
    staged: dict[date, SeriesValue] = {}
    for rate_date, raw_value in rows:
        raw_f = float(raw_value)
        if provider.invert:
            if not math.isfinite(raw_f) or raw_f <= 0:
                raise ValueError("provider returned an implausible macro value")
            value = (1.0 / raw_f) * provider.scale
        else:
            value = raw_f * provider.scale
        if rate_date > today or not math.isfinite(value) or (not allow_nonpositive and value <= 0):
            raise ValueError("provider returned an implausible macro value")
        point = SeriesValue(
            series_id="__pending__",
            rate_date=rate_date,
            value=value,
            source=provider.source,
        )
        prior = staged.get(rate_date)
        if prior is not None and prior.value != point.value:
            raise ValueError("provider returned conflicting duplicate dates")
        staged[rate_date] = point
    return tuple(staged[key] for key in sorted(staged))


def _validate_provider_observations(
    observations: object,
    *,
    series: SeriesSpec,
    provider: ProviderSpec,
    observed_at: datetime,
    start_date: date,
    end_date: date,
) -> tuple[SeriesValue, ...]:
    """Reparse an injected provider result and bind it to trusted metadata."""
    if not isinstance(observations, tuple):
        raise ValueError("provider observations must be a tuple")
    staged: dict[date, SeriesValue] = {}
    for raw in cast("tuple[object, ...]", observations):
        if not isinstance(raw, MacroObservation):
            raise ValueError("provider returned an untyped observation")
        if (
            raw.series_id != series.series_id
            or raw.source != provider.source
            or raw.units != series.units
            or raw.currency is not None
            or raw.observed_at != observed_at
        ):
            raise ValueError("provider observation identity does not match trusted metadata")
        if type(raw.effective_date) is not date:
            raise ValueError("provider effective date must be a date")
        if not _is_nyfed_business_date(raw.effective_date):
            raise ValueError("provider effective date must be a business date")
        if not start_date <= raw.effective_date <= end_date:
            raise ValueError("provider effective date is outside the requested range")
        if type(raw.value) not in {int, float}:
            raise ValueError("provider value must be a number")
        value = float(cast("int | float", raw.value))
        if not math.isfinite(value) or value <= 0:
            raise ValueError("provider value must be finite and positive")
        rebound = MacroObservation.model_validate(
            {
                "series_id": series.series_id,
                "effective_date": raw.effective_date,
                "observed_at": observed_at,
                "value": value,
                "units": series.units,
                "currency": None,
                "source": provider.source,
            },
            strict=True,
        )
        point = SeriesValue(
            series_id=rebound.series_id,
            rate_date=rebound.effective_date,
            value=rebound.value,
            source=rebound.source,
        )
        prior = staged.get(point.rate_date)
        if prior is not None and prior.value != point.value:
            raise ValueError("provider returned conflicting duplicate dates")
        staged[point.rate_date] = point
    return tuple(staged[key] for key in sorted(staged))


def _validated_provider_overrides(
    series_ids: tuple[str, ...],
    provider_overrides: Mapping[str, tuple[ProviderSpec, ...]] | None,
) -> dict[str, tuple[ProviderSpec, ...]]:
    if len(series_ids) != len(set(series_ids)):
        raise ValueError("duplicate series ids are not allowed")
    overrides = dict(provider_overrides or {})
    unexpected = set(overrides).difference(series_ids)
    if unexpected:
        raise ValueError("provider override targets an unrequested series")
    for series_id, providers in overrides.items():
        if (
            series_id != "fed_funds"
            or len(providers) != 1
            or providers[0] is not _NYFED_EFFR_PROVIDER
            or providers[0].kind != "nyfed_effr"
            or providers[0].path
            != "https://markets.newyorkfed.org/api/rates/unsecured/effr/search.json"
            or providers[0].params != {"type": "rate"}
            or providers[0].source != "new_york_fed"
        ):
            raise ValueError("injected provider request budget must be exactly one approved source")
    return overrides


def _fmp_disabled_reason(db_path: Path) -> str:
    try:
        conn = connect_sqlite(
            db_path,
            role=SQLiteConnectionRole.READ_ONLY,
            schema_preflight=True,
        )
        try:
            row = conn.execute(
                "SELECT state FROM provider_circuit_state WHERE provider='fmp'"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return "circuit_unverified"
    if row is None:
        return "circuit_unverified"
    state = str(row[0]).upper()
    if state == "OPEN":
        return "circuit_open"
    if state == "HALF_OPEN":
        return "circuit_half_open"
    return "shared_recovery_only"


def _source_call(attempt: ProviderAttempt, series_id: str) -> source_calls.PendingSourceCall:
    status = {
        AttemptOutcome.OK: source_calls.CallStatus.OK,
        AttemptOutcome.EMPTY: source_calls.CallStatus.NOT_FOUND,
        AttemptOutcome.DISABLED: source_calls.CallStatus.SKIPPED,
        AttemptOutcome.TIMEOUT: source_calls.CallStatus.ERROR,
        AttemptOutcome.ERROR: source_calls.CallStatus.ERROR,
    }[attempt.outcome]
    return source_calls.PendingSourceCall(
        source_name=attempt.source,
        kind=f"macro_series:{series_id}",
        ticker=None,
        status=status,
        latency_ms=attempt.latency_ms,
        record_count=attempt.rows,
        notes=f"{attempt.provider}: {attempt.reason}" if attempt.reason else attempt.provider,
    )


def refresh_series(
    *,
    series_ids: tuple[str, ...],
    db_path: Path,
    yfinance_loader: YFinanceLoader = _default_yfinance_loader,
    fred_loader: FredCsvLoader = _default_fred_csv_loader,
    provider_overrides: Mapping[str, tuple[ProviderSpec, ...]] | None = None,
    provider_loaders: Mapping[str, MacroProviderLoader] | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    now: datetime | None = None,
    dry_run: bool = False,
) -> MacroRefreshReceipt:
    """Finish acquisition first, then persist all staged values atomically."""
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    overrides = _validated_provider_overrides(series_ids, provider_overrides)
    stamp = now or datetime.now(UTC)
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    stamp = stamp.astimezone(UTC)
    today = stamp.date()
    loaders = dict(provider_loaders or {})
    staged: list[SeriesValue] = []
    raw_receipts: list[tuple[str, tuple[ProviderAttempt, ...], int, date | None]] = []
    call_receipts: list[source_calls.PendingSourceCall] = []

    fmp_reason = _fmp_disabled_reason(db_path)
    for series_id in series_ids:
        spec = REGISTRY[series_id]
        attempts: list[ProviderAttempt] = []
        acquired = 0
        newest_acquired: date | None = None
        providers = (*overrides.get(series_id, ()), *spec.providers)
        for provider in providers:
            if provider.kind.startswith("fmp_"):
                attempt = ProviderAttempt(
                    source="FMP",
                    provider=provider.path,
                    outcome=AttemptOutcome.DISABLED,
                    reason=fmp_reason,
                )
                attempts.append(attempt)
                call_receipts.append(_source_call(attempt, series_id))
                continue
            validated: tuple[SeriesValue, ...] = ()
            if provider.kind in {"yfinance", "fred_csv"}:
                loader_fn = yfinance_loader if provider.kind == "yfinance" else fred_loader
                prefix = "macro-yf" if provider.kind == "yfinance" else "macro-fred"
                outcome, rows, latency_ms, reason = _bounded_series_call(
                    loader_fn,
                    provider.path,
                    timeout_seconds=timeout_seconds,
                    thread_prefix=prefix,
                )
                if outcome is AttemptOutcome.OK:
                    try:
                        pending = _validate_rows(
                            rows,
                            provider,
                            today=today,
                            allow_nonpositive=series_id in _NONPOSITIVE_ALLOWED_SERIES,
                        )
                        validated = tuple(
                            SeriesValue(
                                series_id=series_id,
                                rate_date=item.rate_date,
                                value=item.value,
                                source=item.source,
                            )
                            for item in pending
                        )
                    except ValueError as exc:
                        outcome = AttemptOutcome.ERROR
                        reason = redact(exc)
            else:
                loader = loaders.get(provider.kind)
                if loader is None:
                    outcome = AttemptOutcome.DISABLED
                    latency_ms = None
                    reason = "unregistered_provider"
                else:
                    outcome, observations, latency_ms, reason = _bounded_provider_call(
                        loader,
                        spec,
                        provider,
                        observed_at=stamp,
                        start_date=today - timedelta(days=730),
                        end_date=today,
                        timeout_seconds=timeout_seconds,
                    )
                    if outcome is AttemptOutcome.OK:
                        try:
                            validated = _validate_provider_observations(
                                observations,
                                series=spec,
                                provider=provider,
                                observed_at=stamp,
                                start_date=today - timedelta(days=730),
                                end_date=today,
                            )
                        except (ValidationError, ValueError) as exc:
                            outcome = AttemptOutcome.ERROR
                            reason = redact(exc)
            attempt = ProviderAttempt(
                source=provider.source,
                provider=provider.path,
                outcome=outcome,
                reason=reason,
                latency_ms=latency_ms,
                rows=len(validated),
            )
            attempts.append(attempt)
            call_receipts.append(_source_call(attempt, series_id))
            if validated:
                staged.extend(validated)
                acquired = len(validated)
                newest_acquired = validated[-1].rate_date
                break
        raw_receipts.append((series_id, tuple(attempts), acquired, newest_acquired))

    write = SeriesWriteReceipt(inserted=0, updated=0, unchanged=0)
    store_error: str | None = None
    if staged and not dry_run:
        try:
            write = upsert_series_values(tuple(staged), db_path=db_path)
        except SeriesBatchWriteError as exc:
            store_error = redact(exc)
    if not dry_run:
        source_calls.set_db_path(db_path)
        source_calls.log_calls_batch(call_receipts)

    series_receipts: list[SeriesReceipt] = []
    for series_id, raw_attempts, acquired, newest_acquired in raw_receipts:
        cached = latest_series_value(series_id=series_id, db_path=db_path)
        persisted_date = cached.rate_date if cached is not None else None
        effective_date = persisted_date
        if (
            dry_run
            and newest_acquired is not None
            and (effective_date is None or newest_acquired > effective_date)
        ):
            effective_date = newest_acquired
        age = (today - effective_date).days if effective_date is not None else None
        acquired_age = (today - newest_acquired).days if newest_acquired is not None else None
        acquired_is_fresh = (
            acquired > 0 and acquired_age is not None and 0 <= acquired_age <= MAX_CACHED_AGE_DAYS
        )
        effective_is_fresh = age is not None and 0 <= age <= MAX_CACHED_AGE_DAYS
        if acquired_is_fresh and effective_is_fresh and store_error is None:
            availability = SeriesAvailability.FRESH
        elif cached is not None and effective_is_fresh:
            availability = SeriesAvailability.CACHED_DEGRADED
        else:
            availability = SeriesAvailability.UNAVAILABLE
        series_receipts.append(
            SeriesReceipt(
                series_id=series_id,
                availability=availability,
                rows_acquired=acquired,
                cached_through=effective_date,
                cache_age_days=age,
                attempts=raw_attempts,
            )
        )

    available = sum(
        item.availability is not SeriesAvailability.UNAVAILABLE for item in series_receipts
    )
    fresh = sum(item.availability is SeriesAvailability.FRESH for item in series_receipts)
    if store_error is not None or available == 0:
        status = RefreshStatus.FAILED
    elif available < len(series_receipts):
        status = RefreshStatus.PARTIAL
    elif fresh == len(series_receipts):
        status = RefreshStatus.FRESH
    else:
        status = RefreshStatus.CACHED_DEGRADED
    return MacroRefreshReceipt(
        status=status,
        compute_eligible=status in {RefreshStatus.FRESH, RefreshStatus.CACHED_DEGRADED},
        series=tuple(series_receipts),
        write=WriteReceipt(
            inserted=write.inserted,
            updated=write.updated,
            unchanged=write.unchanged,
        ),
        store_error=store_error,
    )


def _exit_code(status: RefreshStatus) -> int:
    return {
        RefreshStatus.FRESH: 0,
        RefreshStatus.CACHED_DEGRADED: 2,
        RefreshStatus.PARTIAL: 3,
        RefreshStatus.FAILED: 1,
    }[status]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--series", help="Comma-separated series IDs; default is all")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--timeout-seconds", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    parser.add_argument("--repo-root", type=Path, default=PROJECT_ROOT)
    parser.add_argument("--db-path", type=Path, default=os.environ.get("EARNINGS_SUMMARY_DB_PATH"))
    args = parser.parse_args(argv)
    ids = (
        tuple(item.strip() for item in args.series.split(",") if item.strip())
        if args.series
        else tuple(REGISTRY)
    )
    missing = tuple(item for item in ids if item not in REGISTRY)
    if missing:
        print(json.dumps({"event": "macro_unknown_series", "series_ids": missing}), file=sys.stderr)
        return 1
    db_path = Path(args.db_path) if args.db_path else _sync_db_path(args.repo_root.resolve())
    receipt = refresh_series(
        series_ids=ids,
        db_path=db_path,
        timeout_seconds=args.timeout_seconds,
        dry_run=args.dry_run,
    )
    print(receipt.model_dump_json(indent=2))
    return _exit_code(receipt.status)


if __name__ == "__main__":
    raise SystemExit(main())
