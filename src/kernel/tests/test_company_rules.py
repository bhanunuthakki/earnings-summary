"""What is fetched or asked for a company is decided by its list, before anything goes out."""

from __future__ import annotations

import ast
import datetime as dt
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from kernel import (
    acquire,
    extract,
    harness,
    insiders,
    ir_docs,
    llm,
    market,
    research,
    roster,
    transcripts,
)
from kernel.store import KernelStore

DAY, TODAY = "2026-09-30", dt.date(2026, 11, 2)
Route = Callable[[KernelStore, str], object]
ROUTES: dict[str, Route] = {
    "filings": lambda s, t: acquire.sec_filings(s, ticker=t, since=DAY),
    "announcements": lambda s, t: acquire.sec_announcements(s, ticker=t, since=DAY),
    "instances": lambda s, t: acquire.sec_instances(s, ticker=t, since=DAY),
    "reports": lambda s, t: acquire.sec_reports(s, ticker=t, today=TODAY),
    "proxy": lambda s, t: acquire.sec_proxy(s, ticker=t, today=TODAY),
    "companyfacts": lambda s, t: acquire.sec_sync(s, ticker=t, period_end=DAY),
    "results page": lambda s, t: acquire.ir_releases(s, ticker=t, since=DAY, today=TODAY),
    "one document": lambda s, t: acquire.fetch(
        s, ticker=t, url="https://example.com/a.pdf", kind="ir_press_release", period_end=DAY
    ),
    "upload": lambda s, t: acquire.local_file(
        s, ticker=t, name="a.txt", content=b"a", kind="ir_press_release", period_end=DAY
    ),
    "decks": lambda s, t: ir_docs.sync(s, t, since=DAY),
    "transcripts": lambda s, t: transcripts.find(s, t, DAY, TODAY),
    "insiders": lambda s, t: insiders.sync(s, t, since=DAY),
    "prices": lambda s, t: market.sync(s, t, market.Yahoo(), today=TODAY),
    "research": lambda s, t: research.acquire_sources(s, t, TODAY),
    "stored figures": lambda s, t: extract.repair_facts(s, t, apply=True),
}


@pytest.fixture
def store(tmp_path: Path, company_rules: None, monkeypatch: pytest.MonkeyPatch) -> KernelStore:
    def out(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"went out: {args}")

    monkeypatch.setattr("requests.get", out)
    monkeypatch.setattr("requests.post", out)
    monkeypatch.setattr(ir_docs, "fetch_public_bytes", out)
    monkeypatch.setattr(market.Yahoo, "quote", out)
    monkeypatch.setattr(llm, "complete", out)
    made = KernelStore.create(tmp_path / "k.db")
    for ticker in ("HELD", "EVAL", "SEEN", "GONE"):
        made.ensure_issuer(ticker)
    made.set_portfolio(["HELD"])
    for name, ticker in (("evaluation", "EVAL"), ("watchlist", "SEEN"), ("evaluation", "GONE")):
        roster.change(made, name, ticker, add=True)
    roster.change(made, "evaluation", "GONE", add=False)
    return made


@pytest.mark.parametrize("ticker", ["GONE", "SEEN", "NEVER"])
@pytest.mark.parametrize("route", ROUTES)
def test_a_company_whose_list_gets_nothing_is_refused_before_any_fetch(
    store: KernelStore, route: str, ticker: str
) -> None:
    store.ensure_issuer(ticker)
    with pytest.raises(roster.OffListError):
        ROUTES[route](store, ticker)
    issuer_id = store.issuer_id(ticker)
    assert issuer_id is not None and store.documents(issuer_id=issuer_id) == []


@pytest.mark.parametrize(
    "purpose", [p for p, r in harness.ROUTES.items() if r.group in harness.COMPANY_WORK]
)
def test_no_ai_call_is_made_for_a_company_off_the_lists(store: KernelStore, purpose: str) -> None:
    if purpose == "ask":  # the owner's own question over what is on file
        return
    with pytest.raises(roster.OffListError):
        llm.call(store, "p", ticker="GONE", purpose=purpose)
    assert store.runs("llm_call") == []


def test_each_list_gets_what_the_rules_say(store: KernelStore) -> None:
    store.mark_peer("PEER")
    everything = {roster.DOCUMENTS, roster.FIGURES, roster.PRICES, roster.MODEL}

    def given(ticker: str) -> set[str]:
        return set(roster.PRESCRIBED[roster.group(store, ticker)])

    assert given("HELD") == given("EVAL") == everything
    assert given("PEER") == {roster.FIGURES, roster.PRICES}
    assert given("SEEN") == given("GONE") == given("NEVER") == set()
    roster.change(store, "evaluation", "GONE", add=True)
    assert given("GONE") == everything  # back on the list, back in scope


def test_a_deck_link_for_a_company_off_the_lists_is_refused(store: KernelStore) -> None:
    link = {"ticker": "GONE", "quarter": "Q3 2026", "label": "Presentation",
            "url": "https://files.quartr.com/a/2026-11-01/b.pdf"}  # fmt: skip
    (got,) = ir_docs.add(store, [link], since=DAY)
    assert (got.status, got.reason) == ("refused", "not_on_a_list")


def test_only_known_modules_reach_the_network() -> None:
    """A new fetch route must live where the company rules are asked."""
    known = {
        "acquire", "ir_docs", "insiders", "sweep", "transcripts", "geography", "market",  # companies
        "roster", "risk", "llm",  # the tracker, funds and rates, models
        "deploy_remote", "host_remote", "gdrive",  # this machine's own services, the owner's Drive
    }  # fmt: skip
    found: set[str] = set()
    for path in Path(acquire.__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if isinstance(node, ast.Call):
                called = ast.unparse(node.func)
                if called in {"requests.get", "requests.post", "urllib.request.urlopen",
                              "acquire.get", "yfinance.Ticker", "yf.Ticker"}:  # fmt: skip
                    found.add(path.stem)
    assert found <= known, found - known
