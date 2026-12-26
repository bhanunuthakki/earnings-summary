"""The disclosure sweep, offline: tag stops, filing items, tone and non-answers, and the
ranked, capped views and readout evidence built on them. Synthetic issuers only."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import requests

from kernel import acquire, extract, loop, market, reader, sweep
from kernel.store import KernelStore


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    yield kernel
    kernel.close()


DAYS = [f"2025-{m:02d}-15" for m in range(1, 11)]
ENDS = [f"2024-{m:02d}-28" for m in range(1, 11)]


def _concept(
    label: str, values: dict[int, float], *, unit: str = "USD", form: str = "10-Q"
) -> dict[str, Any]:
    """A companyfacts concept filed in the filings ``values`` names (index -> value)."""
    entries = [
        {"form": form, "filed": DAYS[i], "accn": f"a-{i}", "val": v, "end": ENDS[i]}
        for i, v in values.items()
    ]
    return {"label": label, "units": {unit: entries}}


def _payload() -> dict[str, Any]:
    early = range(7)
    return {
        "facts": {
            "us-gaap": {
                "Steady": _concept("Steady line", {i: 1.0 for i in range(10)}),
                # a ladder rename: another revenue rung carries the line on
                "Revenues": _concept("Revenues", {i: 100.0 + i for i in early}),
                "RevenueFromContractWithCustomerExcludingAssessedTax": _concept(
                    "Revenue from contracts", {i: 200.0 + i for i in range(6, 10)}
                ),
                # the old rule's nonsense pair: a value within 25%, nothing else in common
                "DeferredTaxAssetsGross": _concept(
                    "Deferred tax assets, gross", dict.fromkeys(early, 50.0)
                ),
                "OperatingLeaseLiability": _concept(
                    "Operating lease liability", dict.fromkeys(range(7, 10), 55.0)
                ),
                # a relabel: same words, new tag
                "PaidSubscribersTotal": _concept(
                    "Total paid subscribers", dict.fromkeys(early, 9.0), unit="pure"
                ),
                "PaidSubscribers": _concept(
                    "Paid subscribers", dict.fromkeys(range(7, 10), 9.5), unit="pure"
                ),
                # an equal value for the same period under a new tag
                "MembershipFees": _concept("Membership fees", dict.fromkeys(early, 30.0)),
                "FeesFromMembers": _concept(
                    "Club income", {5: 30.0, 6: 30.0, 7: 31.0, 8: 32.0, 9: 33.0}
                ),
                # material stops with nothing continuing them
                "SubscriptionRevenue": _concept(
                    "Subscription revenue", {i: 40.0 + i for i in early}
                ),
                "GrossProfit": _concept("Gross profit", {i: 70.0 + i for i in early}),
            }
        }
    }


def test_a_rename_continues_and_only_a_material_stop_is_found(
    store: KernelStore, tmp_path: Path
) -> None:
    ladders = sweep.ladder_lines()
    found = {f["tag"]: f for f in sweep.lifecycle(_payload(), ladders)}
    how = {tag: f["continued_how"] for tag, f in found.items()}
    assert how == {
        "us-gaap:Revenues": "ladder",
        "us-gaap:DeferredTaxAssetsGross": None,
        "us-gaap:PaidSubscribersTotal": "label",
        "us-gaap:MembershipFees": "value",
        "us-gaap:SubscriptionRevenue": None,
        "us-gaap:GrossProfit": None,
    }
    gross = found["us-gaap:GrossProfit"]
    assert (gross["last_value"], gross["last_end"], gross["ran"]) == (76.0, ENDS[6], 7)
    assert gross["as_of"] == ENDS[9]

    def why(tag: str, label: str, kpis: list[str] | None = None) -> str | None:
        return sweep.materiality(tag, label, ladders=ladders, release=[], kpis=kpis or [])

    assert why("us-gaap:DeferredTaxAssetsGross", "Deferred tax assets, gross") is None
    assert why("us-gaap:LeaseCost", "Lease, cost") is None
    assert why("us-gaap:SubscriptionRevenue", "Subscription revenue") == "a segment or revenue line"
    assert (
        why("us-gaap:GrossProfit", "Gross profit") == "the gross profit line the facts ladders use"
    )
    assert why("us-gaap:Visits", "Visits", ["visits"]) == "an owner KPI (visits)"

    store.begin()
    issuer_id = store.ensure_issuer("ACME", list_type="portfolio")
    got = acquire.store_bytes(
        store,
        ticker="ACME",
        source="sec_edgar",
        kind="sec_companyfacts_snapshot",
        url="https://data.sec.gov/api/xbrl/companyfacts/CIK0000000001.json",
        content=json.dumps(_payload()).encode(),
        period_end=None,
    )
    store.ensure_metrics([{"key": "fin:gross_profit", "family": "financial", "label": "gross"}])
    fact = store.insert_one(
        "facts",
        {
            "issuer_id": issuer_id,
            "metric_key": "fin:gross_profit",
            "period_end": ENDS[6],
            "value": 76.0,
            "unit": "USD",
            "raw_label": "us-gaap:GrossProfit",
            "kind": "reported",
            "status": "admitted",
            "document_id": got.document_id,
        },
    )
    assert sweep.stopped_tags(store, issuer_id, "ACME", tmp_path) == 2
    store.commit()
    bodies = sorted(str(a["body"]) for a in store.alerts())
    assert bodies[0].startswith("Gross profit (us-gaap:GrossProfit) stopped after the quarterly")
    assert f"Its last value was 76 USD for the period ending {ENDS[6]} [f:{fact}]" in bodies[0]
    assert "It ran 7 quarterly filings" in bodies[0] and bodies[0].endswith(f"[q:{ENDS[9]}]")
    assert bodies[1].startswith("Subscription revenue") and f"[d:{got.document_id}]" in bodies[1]


def _item(title: str, *parts: tuple[str, int]) -> sweep.Item:
    return sweep.Item(title, " ".join(t for t, _ in parts), parts[0][1], list(parts))


RISK = "Our sales may decline if the FTC restricts app store fees in 2026. "


def test_items_name_the_item_quote_it_and_skip_boilerplate() -> None:
    base = " ".join(f"w{i}" for i in range(400)) + ". "
    novel = " ".join(f"n{i}" for i in range(300)) + ". "
    more = "The matter covers several years of sales in many of our markets. " * 5
    prior = {
        "Part I Item 1": _item("Business", (base + "We sell widgets to retailers.", 1)),
        "Part II Item 9B": _item(
            "Other Information",
            (
                "Disclosure pursuant to Section 219 of the Iran Threat Reduction Act follows. "
                "A limited number of bookings were made at sanctioned properties. " + more,
                2,
            ),
        ),
        "Part II Item 9C": _item(
            "Disclosure Regarding Foreign Jurisdictions", ("Not applicable.", 3)
        ),
        "Part I Item 4": _item("Mine Safety Disclosures", ("None.", 4)),
        "Part I Item 3": _item(
            "Legal Proceedings",
            (
                "We face an antitrust investigation by the EU Commission into our pricing. " + more,
                5,
            ),
        ),
    }
    current = {
        "Part I Item 1": _item(
            "Business", (base + novel + RISK + "Widgets ship worldwide now.", 11)
        ),
        "Part I Item 1C": _item(
            "Cybersecurity",
            ("Our board oversees cybersecurity risk through its audit committee. " * 2, 12),
        ),
        "Part I Item 4": _item("Mine Safety Disclosures", ("None.", 14)),
        "Part I Item 3": _item("Legal Proceedings", ("None.", 15)),
    }
    found = sweep.items(current, prior, end="2025-12-31", listed="... Other Information 39 ...")
    lines = {kind + ": " + line: detail for kind, line, detail in found}
    assert sorted(lines) == [
        "item_added: Part I Item 1C, Cybersecurity, is new in the annual report for 2025-12-31.",
        "item_removed: Part I Item 3, Legal Proceedings, is cut to a short statement in the annual report for 2025-12-31.",
        "item_removed: Part II Item 9B, Other Information, is cut to a short statement in the annual report for 2025-12-31.",
        "item_reworded: Part I Item 1, Business, is reworded in the annual report for 2025-12-31.",
    ]
    removed = lines[
        "item_removed: Part II Item 9B, Other Information, is cut to a short statement in the annual report for 2025-12-31."
    ]
    assert "contents still list it" in removed
    assert (
        '"Disclosure pursuant to Section 219 of the Iran Threat Reduction Act follows." [p:2]'
        in removed
    )
    legal = lines[
        "item_removed: Part I Item 3, Legal Proceedings, is cut to a short statement in the annual report for 2025-12-31."
    ]
    assert legal.startswith('It now reads: "None." [p:15]')
    reworded = lines[
        "item_reworded: Part I Item 1, Business, is reworded in the annual report for 2025-12-31."
    ]
    assert f'Added: "{RISK.strip()}" [p:11]' in reworded
    # not listed in the contents: a real removal
    gone = sweep.items({}, {"Part II Item 9B": prior["Part II Item 9B"]}, end="2025-12-31")
    assert (
        gone[0][1]
        == "Part II Item 9B, Other Information, is no longer in the annual report for 2025-12-31."
    )
    # risk factors and MD&A belong to the similarity detector
    owned = sweep.items(current, prior, end="2025-12-31", owned={"Part I Item 1"})
    assert not [k for k, *_ in owned if k == "item_reworded"]


def test_reserved_and_proxy_items_are_not_removals() -> None:
    real = "Five-year data shows widget revenue of $9 million and steady margins. " * 8
    proxy = (
        "The information required by this item is incorporated herein by reference to our "
        "definitive proxy statement for the annual meeting. "
    )
    code = "Our directors and officers follow a written code of ethics for widgets. " * 12
    prior = {
        "Part II Item 6": _item("Selected Financial Data", (real, 1)),
        "Part II Item 9C": _item("Foreign Jurisdictions", (real, 2)),
        "Part III Item 10": _item("Directors and Officers", (code + proxy, 3)),
        "Part III Item 11": _item("Executive Compensation", (real, 4)),
        "Part III Item 12": _item("Security Ownership", (real, 5)),
        "Part III Item 13": _item("Related Transactions", (real, 6)),
        "Part III Item 14": _item("Accountant Fees", (real, 7)),
        "Part II Item 5": _item("Market for Common Equity", (real, 8)),
        "Part I Item 3": _item("Legal Proceedings", (real, 9)),
    }
    current = {
        "Part II Item 6": _item("Selected Financial Data", ("[RESERVED]", 11)),
        "Part II Item 9C": _item("Foreign Jurisdictions", ("Not Applicable.", 12)),
        "Part III Item 11": _item("Executive Compensation", (proxy, 14)),
        "Part III Item 12": _item(
            "Security Ownership",
            ("Incorporated in this report by reference to our Form DEF 14A.", 15),
        ),
        "Part III Item 13": _item("Related Transactions", (proxy, 16)),
        "Part III Item 14": _item("Accountant Fees", (proxy + code, 17)),
        "Part I Item 3": _item("Legal Proceedings", ("None.", 19)),
    }
    found = sweep.items(current, prior, end="2025-12-31")
    # a long Part III item that points to the proxy is no removal; the two real changes stay
    assert sorted((kind, line.split(",")[0]) for kind, line, _ in found) == [
        ("item_removed", "Part I Item 3"),
        ("item_removed", "Part II Item 5"),
    ]
    # a bare "Item 6. [Reserved]" heading leaves no text: the parser drops the item
    bare = {k: v for k, v in current.items() if k != "Part II Item 6"}
    assert "Part II Item 6" not in str(sweep.items(bare, prior, end="2025-12-31"))
    # and neither the marker nor the proxy pointer is a new item
    new = {k: v for k, v in current.items() if k != "Part I Item 3"}
    assert sweep.items(new, {}, end="2025-12-31") == []


IN_LIEU = "We have responded to Item 18 in lieu of this item."
LAWSUIT = "The EU Commission opened an antitrust investigation into our widget pricing. " * 8


def test_only_a_substantive_item_that_shrank_is_cut_short() -> None:
    contents = "{} A. Operating Results {} B. Liquidity and Capital Resources {}"
    prior = {
        "Part III Item 17": _item("Financial Statements", (IN_LIEU, 1)),
        "Part I Item 5": _item("Operating Review", (contents.format(59, 59, 73), 2)),
        "Part II Item 13": _item("Defaults", ("DEFAULTS, ARREARAGES AND DELINQUENCIES None.", 3)),
        "Part II Item 9B": _item("Other Information", ("No director adopted a trading plan.", 4)),
        "Part I Item 2": _item("Properties", ("We lease offices in many cities. " * 10, 5)),
        "Part I Item 3": _item("Legal Proceedings", (LAWSUIT, 6)),
    }
    current = {
        "Part III Item 17": _item("Financial Statements", (IN_LIEU, 11)),
        "Part I Item 5": _item("Operating Review", (contents.format(63, 63, 78), 12)),
        "Part II Item 13": _item("Defaults", ("None.", 13)),  # short before, short now
        "Part I Item 2": _item("Properties", ("We lease offices in many cities. " * 9, 15)),
        "Part I Item 3": _item("Legal Proceedings", ("See Note 9 to the statements.", 16)),
    }
    # 9B: listed with no text kept, but it was one line a year earlier too
    found = sweep.items(current, prior, end="2025-12-31", listed="Other Information 39")
    ((kind, line, detail),) = found
    assert kind == "item_removed"
    assert line.startswith("Part I Item 3, Legal Proceedings, is cut to a short statement in")
    assert detail.startswith('It now reads: "See Note 9 to the statements." [p:16]')


def test_a_short_item_past_part_one_is_kept_by_the_parser() -> None:
    filler = "Words of the business section that run on. " * 10
    html = (
        "<p>Part I</p><p>Item 1. Business 3</p><p>Item 9B. Other Information 39</p>"
        f"<p>PART I</p><p>Item 1. Business</p><p>{filler}</p>"
        "<p>Item 9B. Other Information</p><p>None.</p><p>Item 9C. Disclosure</p><p>Not applicable.</p>"
    ).encode()
    rows = extract.section_rows(html, document_id=1)
    kept = {json.loads(r["locator_json"])["item"]: r["text"] for r in rows}
    assert kept["9B"] == "None." and kept["9C"] == "Not applicable."
    assert json.loads(rows[-1]["locator_json"])["extractor"].endswith("@3")


def test_drop_cap_headings_and_running_page_headers_do_not_lose_items() -> None:
    filler = "Words of the business section that run on. " * 10
    html = (
        "<p>Part I</p><p>Item 1. Business 3</p><p>Item 7. Other 9</p>"
        f"<p>PART I</p><p>I tem 1. Business</p><p>{filler}</p>"
        f"<p>Part I</p><p>{filler}</p>"  # a running page header inside Part I
        f"<p>P art II</p><p>I tem 7. Other</p><p>{filler}</p><p>Part II</p><p>{filler}</p>"
    ).encode()
    rows = extract.section_rows(html, document_id=1)
    places = [
        (json.loads(r["locator_json"]).get("part"), json.loads(r["locator_json"])["item"])
        for r in rows
    ]
    assert [p for p in places if p[1] not in ("", "cover")] == [("I", "1"), ("II", "7")]
    assert ("I", "") not in places[2:]  # the running header made no item-less section


def test_picks_take_the_longest_novel_consequential_sentences() -> None:
    before = [("The same risk sentence stays here today for all of us.", 1)]
    now = [
        ("The same risk sentence stays here today for all of us.", 2),
        ("A wholly novel risk about tariffs from the Commerce Department appears now.", 3),
        ("We like our team and our culture very much indeed.", 4),
    ]
    added, removed = sweep.picks(now, before)
    assert added == [now[1]] and removed == []
    assert sweep.boilerplate("Not applicable.") and sweep.boilerplate("None")
    assert sweep.boilerplate("The information is incorporated by reference to our proxy statement.")
    assert not sweep.boilerplate(
        "We adopted a new trading plan under Rule 10b5-1 in the quarter. " * 2
    )


def test_guidance_cadence_outlook_phrases_and_overlap() -> None:
    assert sweep.cadence([1, 2, 3], 9) is None  # under four guided quarters
    assert sweep.stopped(sweep.cadence([1, 2, 3, 4], 7))  # three silent, longest gap one
    assert not sweep.stopped(sweep.cadence([1, 3, 5, 7], 9))  # its own two-quarter habit
    assert not sweep.stopped(sweep.cadence([1, 2, 3, 4], 5))  # one quarter is not a stop
    text = "Business Performance and Outlook. Recently Adopted Accounting Guidance applies."
    assert sweep.outlooks(text) == {"Business Performance and Outlook"}
    assert sweep.overlap("a b c d", "a b c e") == 3 / 5
    assert sweep.bucket("2026-01-31") == sweep.bucket("2025-12-31") == "2025Q4"
    assert sweep.month("2026-09-30") == "Sep'26"


def _section_doc(store: KernelStore, issuer_id: int, end: str, mdna: str, risk: str) -> None:
    doc = store.insert_one(
        "documents", {"issuer_id": issuer_id, "kind": "sec_annual_report", "period_end": end}
    )
    for part, item, body in [("I", "1A", risk), ("II", "7", mdna)]:  # a 10-K layout
        locator = json.dumps({"part": part, "item": item})
        store.insert_one(
            "passages",
            {"document_id": doc, "kind": "section", "locator_json": locator, "text": body},
        )


def test_section_similarity_ranks_each_name_and_quotes_the_change(store: KernelStore) -> None:
    store.begin()
    words = "The " + " ".join(f"w{i}" for i in range(200)) + "."
    rewritten = (
        " ".join(a + b for a in "abcdefghij" for b in "klmnopqrstuvwxyz")
        + ". We expect regulators in the EU to cap interchange fees from 2027 onward. "
        + words
    )
    for n, ticker in enumerate(["ACME", "BETA", "CORP", "DELT"]):
        issuer_id = store.ensure_issuer(ticker, list_type="portfolio")
        _section_doc(store, issuer_id, "2024-12-31", words, words)
        _section_doc(
            store, issuer_id, "2025-12-31", rewritten if n == 0 else f"{words} x{n}", words
        )
    assert sweep.similarity(store) == {"ACME": 1}
    assert sweep.similarity(store) == {"ACME": 0}  # stored once
    store.commit()
    (alert,) = store.alerts()
    body = str(alert["body"])
    assert body.startswith("The MD&A section of the annual report for 2025-12-31 was rewritten")
    assert (
        'Added: "We expect regulators in the EU to cap interchange fees from 2027 onward."' in body
    )
    assert body.endswith("[q:2025-12-31]") and sweep.rank(alert) == 4


def _consensus(store: KernelStore, ticker: str, end: str, value: float) -> None:
    store.add_series(
        [
            {
                "series_key": f"surprise:{ticker}:eps_pct:{end}",
                "ticker": ticker,
                "kind": "consensus",
                "observed_on": "2026-11-01",
                "period_end": end,
                "value": value,
                "unit": "percent",
                "currency": None,
                "publisher": "yahoo_finance",
                "detail_json": None,
                "captured_at": "2026-11-01T00:00:00",
                "supersedes_id": None,
            }
        ]
    )


def _scores(store: KernelStore, ticker: str, end: str, score: float, quote: str | None) -> None:
    scores = {"Jane Roe": {"score": score, "rationale": "r", "passage_id": 9, "quote": quote}}
    detail = {"ticker": ticker, "period_end": end, "scores": scores}
    store.insert_one(
        "runs",
        {
            "job": "tone",
            "started_at": "2026-11-01",
            "status": "ok",
            "detail_json": json.dumps(detail | {"prompt_version": sweep.TONE_PROMPT}),
        },
    )


def test_tone_shift_is_against_the_own_history_after_the_surprise_fit(
    store: KernelStore,
) -> None:
    ends = ("2026-03-31", "2026-06-30", "2026-09-30")
    store.begin()
    issuer_id = store.ensure_issuer("ACME", list_type="portfolio")
    for i in range(4):  # the book: tone rises 0.01 per surprise point
        for j, end in enumerate(ends):
            cut = 2.0 * i + j
            _scores(store, f"T{i}", end, 0.01 * cut, None)
            _consensus(store, f"T{i}", end, cut)
    calls: dict[str, list[Any]] = {end: [] for end in ends}
    for end, score in zip(ends, (0.01, 0.03, 0.62), strict=True):
        _scores(store, "ACME", end, score, f"We will grow {end}" if end != ends[0] else None)
    for end in ends[:2]:
        _consensus(store, "ACME", end, 1.0 if end == ends[0] else 3.0)
    assert sweep.tone_shift(store, issuer_id, "ACME", calls) == "no_surprise"
    _consensus(store, "ACME", ends[2], 2.0)
    assert sweep.tone_shift(store, issuer_id, "ACME", calls) == 1
    assert sweep.tone_shift(store, issuer_id, "ACME", calls) == 0  # stored once
    store.commit()
    (alert,) = store.alerts()
    body = str(alert["body"])
    assert body.startswith(
        "Jane Roe's answer tone on the 2026-09-30 call rose above what the earnings surprise"
    )
    assert "a caution, not good news" in body
    assert "Scores by call: Mar'26 +0.0, Jun'26 +0.0, Sep'26 +0.6" in body
    assert "EPS surprise +2.0% on this call" in body and "mean of 2 earlier calls" in body
    assert (
        'Jun\'26: "We will grow 2026-06-30" [p:9] Sep\'26: "We will grow 2026-09-30" [p:9]' in body
    )
    assert sweep.rank(alert) == 3
    assert sweep.parse_tone('{"tone": {"Jane Roe": {"score": 3, "rationale": "x"}}}') == {
        "Jane Roe": (1.0, "x", "")
    }
    assert sweep.parse_tone("not json") == {}


def _gaap_eps(store: KernelStore, ticker: str, end: str, value: float) -> None:
    store.ensure_metrics([{"key": "fin:eps_diluted", "family": "financial", "label": "eps"}])
    store.insert_one(
        "facts",
        {
            "issuer_id": store.ensure_issuer(ticker),
            "metric_key": "fin:eps_diluted",
            "period_end": end,
            "period_type": f"Q{int(end[5:7]) // 3}",
            "dims_json": "{}",
            "value": value,
            "unit": "per_share",
            "kind": "reported",
            "status": "admitted",
        },
    )


class _Adjusted:
    """A source whose surprise table sets GAAP actuals against adjusted estimates."""

    publisher = "street_feed"

    def quote(self, ticker: str) -> dict[str, Any]:
        return {"price": 50.0, "currency": "USD"}

    def history(self, ticker: str, start: str) -> list[tuple[str, float]]:
        return []

    def bars(self, ticker: str, start: str) -> list[market.Bar]:
        return []

    def estimates(self, ticker: str) -> dict[str, list[dict[str, Any]]]:
        def row(end: str, actual: float, estimate: float) -> dict[str, Any]:
            share = (actual - estimate) / estimate
            return {"period": end, "epsActual": actual, "epsEstimate": estimate,
                    "surprisePercent": share}  # fmt: skip

        return {
            "surprise": [
                row("2026-03-31", 0.70, 0.72),  # GAAP, but a small miss: nothing to doubt
                row("2026-06-30", 0.20, 0.80),  # GAAP 0.21 against an adjusted 0.80
                row("2026-09-30", 1.60, 0.80),  # an adjusted actual: GAAP was 0.30
            ]
        }


def test_a_gaap_actual_against_an_adjusted_estimate_is_marked_and_not_read(
    store: KernelStore,
) -> None:
    store.begin()
    for end, eps in (("2026-03-31", 0.70), ("2026-06-30", 0.21), ("2026-09-30", 0.30)):
        _gaap_eps(store, "ACME", end, eps)
    store.commit()
    source = _Adjusted()
    market.sync(store, "ACME", source, today=dt.date(2026, 11, 20), consensus=source)
    marked: dict[str, Any] = {}
    for key in store.series_keys("ACME", "consensus"):
        (row,) = store.series(key)
        assert row["publisher"] == "street_feed"
        marked[key[-10:]] = json.loads(row["detail_json"])
    assert [marked[e].get("basis_mismatch") for e in sorted(marked)] == [None, True, None]
    assert marked["2026-06-30"]["basis"] == market.MIXED_BASIS
    assert sweep.surprise(store, "ACME", "2026-06-30") is None
    assert sweep.surprise(store, "ACME", "2026-03-31") == pytest.approx(-2.7778, abs=1e-3)
    assert sweep.surprise(store, "ACME", "2026-09-30") == 50.0  # a real beat, capped


def test_stored_mixed_basis_misses_do_not_move_the_book_wide_tone_fit(store: KernelStore) -> None:
    ends = ("2026-03-31", "2026-06-30", "2026-09-30")
    store.begin()
    acme = store.ensure_issuer("ACME", list_type="portfolio")
    for i in range(4):  # the book: tone rises 0.01 per surprise point
        for j, end in enumerate(ends):
            cut = 2.0 * i + j
            _scores(store, f"T{i}", end, 0.01 * cut, None)
            _consensus(store, f"T{i}", end, cut)
    for end, score, cut in zip(ends, (0.01, 0.03, 0.02), (1.0, 3.0, 2.0), strict=True):
        _scores(store, "ACME", end, score, None)
        _consensus(store, "ACME", end, cut)
    calls: dict[str, list[Any]] = {end: [] for end in ends}
    clean = sweep.tone_histories(store, "ACME", calls)
    for end, percent in zip(ends, (-72.0, -78.0, -82.0), strict=True):  # rows from before the mark
        _scores(store, "MIXD", end, 0.9, None)  # confident calls beside a false miss
        _consensus(store, "MIXD", end, percent)
        _gaap_eps(store, "MIXD", end, 0.2)
        row = dict(store.series(f"surprise:MIXD:eps_pct:{end}")[0])
        row |= {"captured_at": "2026-11-02T00:00:00", "detail_json": json.dumps({"actual": 0.21})}
        del row["id"]
        store.add_series([row])
    assert not isinstance(clean, str)
    assert sweep.tone_histories(store, "ACME", calls) == clean
    assert sweep.tone_shift(store, acme, "ACME", calls) == 0
    mixed = store.ensure_issuer("MIXD")
    assert sweep.tone_shift(store, mixed, "MIXD", calls) == "no_surprise"
    store.commit()


def _turn(pid: int, speaker: str, text: str) -> dict[str, Any]:
    return {"id": pid, "speaker": speaker, "text": text, "locator_json": "{}"}


def _call(base: int, answers: list[str]) -> list[dict[str, Any]]:
    rows = [_turn(base, "Operator", "Our first question comes from Bob Ray with Firm A.")]
    for n, said in enumerate(answers):
        rows += [
            _turn(base + 2 * n + 1, "Bob Ray", "A question?"),
            _turn(base + 2 * n + 2, "Jane Roe", said),
        ]
    return rows


def test_non_answers_are_counted_in_code_and_a_rise_is_flagged(store: KernelStore) -> None:
    plain_answers = [
        "Demand was strong in every region we serve today.",
        "Costs fell by a few points this quarter.",
    ]
    dodges = [
        "We're not going to comment on pricing for next year at this point.",
        "It is too early to say what the second half looks like for us.",
        "We don't guide to that metric and we won't start now.",
        "Demand was strong in every region we serve today.",
    ]
    said = sweep.non_answers([r for r in _call(100, dodges) if r["speaker"] == "Jane Roe"])
    assert [pid for _, pid in said] == [102, 104, 106]
    calls = {"2026-03-31": _call(10, plain_answers), "2026-06-30": _call(30, plain_answers)}
    calls["2026-09-30"] = _call(100, dodges)
    store.begin()
    issuer_id = store.ensure_issuer("ACME", list_type="portfolio")
    assert sweep.non_answer_rises(store, issuer_id, calls) == 1
    store.commit()
    (alert,) = store.alerts()
    body = str(alert["body"])
    assert body.startswith("Jane Roe declined to answer more often on the 2026-09-30 call")
    assert "Non-answers by call: Mar'26 0, Jun'26 0, Sep'26 3" in body
    assert '"We\'re not going to comment on pricing for next year at this point." [p:102]' in body


def _panel(base: int, executives: list[str]) -> list[dict[str, Any]]:
    """A complete call: ten questions from one analyst, answered in turn by ``executives``."""
    rows = [_turn(base, "Operator", "Our first question comes from Bob Ray with Firm A.")]
    for n in range(10):
        rows += [
            _turn(base + 2 * n + 1, "Bob Ray", "A question?"),
            _turn(base + 2 * n + 2, executives[n % len(executives)], "An answer."),
        ]
    return rows


def test_speaker_changes_need_complete_calls_and_an_established_executive(
    store: KernelStore,
) -> None:
    calls = {
        "2026-03-31": _panel(100, ["Jane Roe", "Tom Ash"]),
        "2026-06-30": _panel(200, ["Jane Roe", "Tom Ash"]),
        "2026-09-30": _panel(300, ["Jane Roe", "Sam New"]),
    }
    store.begin()
    issuer_id = store.ensure_issuer("ACME", list_type="portfolio")
    summary = {**calls, "2026-12-31": _call(400, ["An answer.", "Another."])}
    assert sweep.speaker_changes(store, issuer_id, summary) == 0  # the latest copy is a summary
    assert sweep.speaker_changes(store, issuer_id, calls) == 2
    store.commit()
    bodies = sorted(str(r["body"]) for r in store.alerts())
    assert bodies[0].startswith("Sam New answered analysts on the 2026-09-30 call and spoke on")
    assert bodies[1].startswith(
        "Tom Ash, who answered analysts on the 2026-03-31 and 2026-06-30 calls, did not speak "
        "on the 2026-09-30 call. [p:204]"
    )


def _alert_row(store: KernelStore, issuer_id: int, kind: str, body: str, day: str) -> int:
    return store.insert_one(
        "alerts",
        {"issuer_id": issuer_id, "kind": f"disclosure:{kind}", "body": body, "created_at": day},
    )


def _back(days: int) -> str:
    return (dt.datetime.now(dt.UTC) - dt.timedelta(days=days)).isoformat(timespec="seconds")


def _open(store: KernelStore) -> set[int]:
    return {int(r["id"]) for r in store.alerts()}


def test_hygiene_closes_cut_unmarked_stale_and_replaced_alerts(store: KernelStore) -> None:
    store.begin()
    acme = store.ensure_issuer("ACME", list_type="portfolio")
    beta = store.ensure_issuer("BETA", list_type="portfolio")
    recent, q3, q2 = _back(5), "[q:2026-09-30]", "[q:2026-06-30]"

    def add(kind: str, body: str, day: str = recent, issuer_id: int = acme) -> int:
        return _alert_row(store, issuer_id, kind, body, day)

    closed = {
        add("metric_relabeled", f"A tag continues as another. {q3}"),
        add("analyst_roster_change", "Most analysts were new."),
        add("item_removed", "Part II Item 9B is gone. [p:1]"),  # from before the [q:] mark
        add("non_answer_rise", f"Jane Roe declined more often. {q3}", _back(181)),
        add("guidance_withdrawn", f"No guidance after June. {q2}"),
    }
    kept = {
        add("guidance_withdrawn", f"No guidance after September. {q3}"),
        add("guidance_withdrawn", "The MD&A heading is gone. [q:2026-09-26]"),  # a 52-week end
        add("guidance_withdrawn", f"No guidance after June. {q2}", issuer_id=beta),
        add("item_removed", f"Part I Item 3 is gone. {q2}"),
        add("non_answer_rise", f"Tom Ash declined more often. {q2}", _back(179), beta),
    }
    for end in ("2026-06-30", "2026-09-30"):  # each quarter's stopped readout stays its own note
        row = {"issuer_id": acme, "kind": loop.REFUSED_ALERT, "created_at": recent}
        kept.add(store.insert_one("alerts", row | {"body": f"Refused. [q:{end}]"}))
    store.commit()
    assert sweep.hygiene(store) == len(closed)
    assert not store.in_transaction and _open(store) == kept
    rows = {int(r["id"]): r["resolved_at"] for r in store.alerts(open_only=False)}
    assert set(rows) == closed | kept and all(rows[i] for i in closed)  # closed, never deleted
    assert sweep.hygiene(store) == 0


def test_hygiene_never_closes_a_definition_change(store: KernelStore) -> None:
    store.begin()
    acme = store.ensure_issuer("ACME", list_type="portfolio")
    kept = {
        _alert_row(store, acme, "definition_changed", f"The 10-Q restated. [q:{end}]", day)
        for end, day in (("2024-12-31", _back(700)), ("2026-06-30", _back(5)))
    }
    kept.add(_alert_row(store, acme, "definition_changed", "A restated. [q:2026-09-30]", _back(5)))
    store.commit()
    assert sweep.hygiene(store) == 0 and _open(store) == kept


def _annual_items(
    store: KernelStore, issuer_id: int, end: str, found: dict[str, tuple[str, list[str]]]
) -> dict[str, int]:
    """One annual report of ``Part <p> Item <n>`` -> (title, passages); first passage ids."""
    doc = store.insert_one(
        "documents", {"issuer_id": issuer_id, "kind": "sec_annual_report", "period_end": end}
    )
    first: dict[str, int] = {}
    for key, (title, texts) in found.items():
        _, part, _, number = key.split(" ")
        locator = json.dumps({"part": part, "item": number, "title": title})
        for text in texts:
            row = {"document_id": doc, "kind": "section", "locator_json": locator, "text": text}
            first.setdefault(key, store.insert_one("passages", row))
    return first


def test_hygiene_closes_item_alerts_the_current_rules_would_not_raise(store: KernelStore) -> None:
    store.begin()
    acme = store.ensure_issuer("ACME", list_type="portfolio")
    proxy = "The information is incorporated herein by reference to our definitive proxy statement."
    legal, plans = "Part I Item 3", "Part II Item 9B"
    was = {
        "Part III Item 17": ("Financial Statements", [IN_LIEU]),
        "Part II Item 6": ("Selected Financial Data", [LAWSUIT]),
        "Part III Item 11": ("Executive Compensation", [LAWSUIT]),
        legal: ("Legal Proceedings", [LAWSUIT]),
        plans: ("Other Information", ["A short first line of the item. ", LAWSUIT]),
        "Part II Item 5": ("Market for Common Equity", [LAWSUIT]),
    }
    now = {
        "Part III Item 17": ("Financial Statements", ["131", IN_LIEU]),  # a page number first
        "Part II Item 6": ("[RESERVED]", ["ACME Inc. | Form 10-K 40"]),
        "Part III Item 11": ("Executive Compensation", [proxy]),
        "Part III Item 10": ("Directors", [f"{proxy} {LAWSUIT}"]),
        legal: ("Legal Proceedings", ["None."]),
        plans: ("Other Information", ["A short first line of the item."]),
    }
    before = _annual_items(store, acme, "2024-12-31", was)
    after = _annual_items(store, acme, "2025-12-31", now)

    def cut(key: str, end: str = "2025-12-31") -> int:
        body = (
            f"{key}, {was[key][0]}, is cut to a short statement in the annual report for {end}. "
            f'It now reads: "..." [p:{after[key]}]. The prior annual report said: "..." '
            f"[p:{before[key]}] [q:{end}]"
        )
        return _alert_row(store, acme, "item_removed", body, _back(5))

    def gone(key: str) -> int:
        body = (
            f"{key}, {was[key][0]}, is no longer in the annual report for 2025-12-31. "
            f'The prior annual report said: "..." [p:{before[key]}] [q:2025-12-31]'
        )
        return _alert_row(store, acme, "item_removed", body, _back(5))

    closed = {
        cut("Part II Item 6"),
        gone("Part II Item 6"),  # the parser kept no text for a bare [Reserved] heading
        cut("Part III Item 11"),
        cut("Part III Item 17", "2026-12-31"),  # a false later alert replaces no real one
        _alert_row(
            store,
            acme,
            "item_added",
            f"Part III Item 10, Directors, is new in the annual report for 2025-12-31. "
            f'It opens: "..." [p:{after["Part III Item 10"]}] [q:2025-12-31]',
            _back(5),
        ),
    }
    kept = {cut(legal), cut(plans), gone("Part II Item 5")}
    store.commit()
    assert sweep.hygiene(store) == len(closed)
    assert _open(store) == kept
    assert sweep.hygiene(store) == 0


def test_a_filing_period_is_not_its_cover_page_date() -> None:
    def concept(*rows: tuple[str, str], **span: str) -> dict[str, Any]:
        entries = [
            {"form": "10-K", "filed": "2025-12-22", "accn": accn, "val": 1.0, "end": end, **span}
            for accn, end in rows
        ]
        return {"units": {"USD": entries}}

    payload = {
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": concept(
                    ("full", "2025-12-15"), ("balances", "2025-12-15"), ("cover", "2025-12-15")
                )
            },
            "us-gaap": {
                "CommonStockSharesOutstanding": concept(
                    ("full", "2025-12-16"), ("balances", "2025-12-16")
                ),
                "InterestExpenseNonoperating": concept(
                    ("full", "2024-10-31"),
                    ("full", "2025-10-31"),
                    ("full", "2099-12-31"),
                    start="2023-11-01",
                ),
                "StockRepurchaseProgramRemainingAuthorizedRepurchaseAmount1": concept(
                    ("full", "2025-12-10")  # a balance stated after the period end
                ),
                "Goodwill": concept(("balances", "2025-10-31"), ("ahead", "2099-12-31")),
            },
        }
    }
    assert sweep.filings(payload) == {
        "full": ("2025-12-22", "2025-10-31"),
        "balances": ("2025-12-22", "2025-10-31"),
        "cover": ("2025-12-22", "2025-12-15"),  # nothing else to date it by
        "ahead": ("2025-12-22", ""),
    }


def test_a_sweep_pass_ends_with_hygiene_even_when_the_fetch_fails(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def offline(*_: object, **__: object) -> list[acquire.Acquired]:
        raise requests.ConnectionError("offline")

    monkeypatch.setattr(acquire, "sec_reports", offline)
    store.begin()
    acme = store.ensure_issuer("ACME", list_type="portfolio")
    _alert_row(store, acme, "metric_relabeled", "A tag continues as another.", _back(5))
    store.commit()
    done = sweep.run(store, "ACME", tmp_path)
    assert (done["items"], done["closed"]) == ("fetch_failed:ConnectionError", 1)
    assert _open(store) == set()
    assert "closed" not in sweep.run(store, "ACME", tmp_path)


def test_views_rank_cap_hide_cut_kinds_and_feed_the_readout(store: KernelStore) -> None:
    store.begin()
    issuer_id = store.ensure_issuer("ACME", list_type="portfolio")
    q3, q2 = "[q:2026-09-30]", "[q:2026-06-30]"
    _alert_row(store, issuer_id, "analyst_roster_change", "Most analysts were new.", "2026-11-01")
    _alert_row(store, issuer_id, "metric_relabeled", "A tag continues as another.", "2026-11-01")
    _alert_row(store, issuer_id, "item_removed", "Part II Item 9B is gone. [p:1]", "2026-11-01")
    for n in range(6):
        _alert_row(
            store, issuer_id, "executive_speaker_change", f"E{n} spoke. [p:1] {q3}", "2026-11-02"
        )
    top = _alert_row(
        store,
        issuer_id,
        "metric_discontinued",
        f"Visits stopped. It is an owner KPI (visits). {q3}",
        "2026-11-02",
    )
    _alert_row(store, issuer_id, "guidance_withdrawn", f"No guidance. [f:1] {q2}", "2026-08-02")
    old = _alert_row(
        store, issuer_id, "transcript_topic_disappeared", "GMV went quiet. [p:1]", "2026-11-03"
    )
    store.commit()
    groups = sweep.grouped(store.alerts())
    assert [(t, e, len(rows)) for t, e, rows in groups] == [
        ("ACME", "2026-09-30", 8),
        ("ACME", "2026-06-30", 1),
    ]
    first = groups[0][2]
    assert first[0]["id"] == top and first[-1]["id"] == old  # unmarked: dated by when found
    assert sweep.period(first[-1]) == "2026-09-30"
    html = reader.triage_page(store)
    assert "2026-09-30</td>" in html and "2026-06-30</td>" in html
    alerts = html[html.index("<section id='alerts'>") :].split("</section>", 1)[0]
    assert alerts.count("<details") == 1  # the definitions; an alert waits, so none is folded
    assert all(f"E{n} spoke." in alerts for n in range(6)) and alerts.count("/dismiss'") >= 9
    assert "Disclosure changes" not in reader.today(store, "2026-09-30", Path("."))
    assert "roster" not in html and "relabeled" not in html and "9B" not in html
    assert "[q:" not in html and "title='A material XBRL line" in html
    assert "What these measure" in html
    evidence = sweep.for_period(store, issuer_id, "2026-09-30")
    assert [e["rank"] for e in evidence][:2] == [1, 5] and len(evidence) == 8
    assert evidence[0]["said"] == "Visits stopped. It is an owner KPI (visits)."
    assert sweep.for_period(store, issuer_id, "2025-12-31") == []
    bundle_keys = set(loop.evidence(store, "ACME", "2026-09-30"))
    assert "disclosure_changes" in bundle_keys
    assert "disclosure_changes" not in loop.evidence(store, "ACME", "2025-12-31")
