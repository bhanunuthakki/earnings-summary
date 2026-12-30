"""``dcf_tier``: which kind of DCF each company needs.

The company's list decides (``directives/dcf_valuation.md`` owns the rule): a Portfolio name needs
a model built on its own drivers, an Evaluation name the standard workbook, a Watchlist name none.
The owner can set another tier for one company. Each change is a row in ``runs``
(``dcf_tier_override:<T>``); the newest one counts, and ``default`` ends it.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any, NamedTuple, cast

from kernel import dcf, dcf_drivers, issuers, roster
from kernel.store import KernelStore

JOB = "dcf_tier_override"
TIERS = ("tier_a", "tier_b", "none")
DEFAULT = "default"  # given as a tier, it ends the owner's override
OF_LIST = {"Portfolio": "tier_a", "Evaluation": "tier_b", "Watchlist": "none"}


class Tier(NamedTuple):
    """The tier of one company and where it comes from."""

    group: str  # its list; empty for a company on none
    tier: str
    built: bool  # a driver specification is in ``dcf_specs``
    override: dict[str, Any] | None  # the owner's choice, when one stands

    @property
    def state(self) -> str:
        """The tier, or ``tier_a_pending`` while its driver specification is not written."""
        return "tier_a_pending" if self.tier == "tier_a" and not self.built else self.tier


def _has_specialized_model(store: KernelStore, ticker: str) -> bool:
    """True when the company's latest DCF uses any specialized non-``fcff`` engine registered in
    ``dcf.ENGINES`` (e.g. ``platform_fcfe``, ``bank_excess_return``, ``meli_sotp``)."""
    latest = dcf.latest(store, ticker)
    if latest is None:
        return False
    detail = cast(dict[str, Any], json.loads(latest["detail_json"] or "{}"))
    engine = str(detail.get("engine") or "")
    return engine in dcf.ENGINES and engine != "fcff"


def of(store: KernelStore, ticker: str, group: str | None = None) -> Tier:
    """The tier in force; ``group`` saves the look-up of a caller that knows the list."""
    ticker = issuers.kernel_ticker(ticker)
    group = roster.groups(store).get(ticker, "") if group is None else group
    row = store.last_detail(f"{JOB}:{ticker}")
    chosen = cast(dict[str, Any], json.loads(row["detail_json"])) if row else {}
    override = chosen if chosen.get("tier") in TIERS else None
    tier = str(override["tier"]) if override else OF_LIST.get(group, "none")
    built = dcf_drivers.load_spec(ticker) is not None or _has_specialized_model(store, ticker)
    return Tier(group, tier, built, override)


def set_tier(
    store: KernelStore, ticker: str, tier: str, reason: str, *, save_run: bool = False
) -> dict[str, Any]:
    """The owner's tier for one company, or ``default`` to follow its list again. Without
    ``save_run`` it only shows what would change."""
    ticker, reason = issuers.kernel_ticker(ticker), " ".join(reason.split())
    if tier not in (*TIERS, DEFAULT):
        raise dcf.DcfError(f"unknown tier {tier!r}; one of {', '.join((*TIERS, DEFAULT))}")
    if store.issuer_id(ticker) is None:
        raise dcf.DcfError(f"{ticker} is not a company in this database")
    if not reason:
        raise dcf.DcfError(f"{ticker}: a tier needs a reason")
    before = of(store, ticker)
    now = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    detail = {"tier": tier, "reason": reason, "by": "owner", "at": now}
    override = None if tier == DEFAULT else detail
    after = before._replace(
        tier=tier if override else OF_LIST.get(before.group, "none"), override=override
    )
    if save_run:
        store.log_run(f"{JOB}:{ticker}", detail, at=now)
    return {
        "ticker": ticker,
        "status": "saved" if save_run else "preview",
        "list": before.group or None,
        "before": before.state,
        "after": after.state,
        **detail,
    }
