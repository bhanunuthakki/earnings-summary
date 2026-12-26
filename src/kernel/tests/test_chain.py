"""Value-chain peers (kernel.chain): synthetic issuers and segment lines; no network."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import calc, chain, facts, loop
from kernel.store import KernelStore

B = 1_000_000_000
ENDS = [f"{y}-{md}" for y in (2024, 2025, 2026) for md in ("03-31", "06-30", "09-30", "12-31")]
OFFSET = [f"{y}-{md}" for y in (2024, 2025, 2026) for md in ("02-28", "05-31", "08-31", "11-30")]
AS_OF = dt.date(2027, 1, 20)
MAP: dict[str, Any] = {
    "ticker": "ACME",
    "status": "proposed, not reviewed",
    "segments": [
        {
            "name": "Cloud",
            "line": {
                "metric": "segment:revenue",
                "dims": {"segment": "Cloud"},
                "operating": {"metric": "segment:operating_income", "dims": {"segment": "Cloud"}},
            },
            "links": [
                {"name": "Pea", "ticker": "PEA", "role": "competitor", "comparable": "direct",
                 "line": {"metric": "fin:revenue", "dims": {},
                          "operating": {"metric": "fin:operating_income", "dims": {}}}},
                {"name": "Peb hosting", "ticker": "PEB", "role": "competitor",
                 "comparable": "direct", "line": {"metric": "segment:revenue",
                                                  "dims": {"segment": "Hosting"}}},
                {"name": "Pec", "ticker": "PEC", "role": "competitor", "comparable": "direct",
                 "line": {"metric": "fin:revenue", "dims": {}}},
                {"name": "Ped", "ticker": "PED", "role": "competitor", "comparable": "partial",
                 "line": {"metric": "fin:revenue", "dims": {}}, "reason": "mixed segment"},
                {"name": "Private Co", "ticker": None, "role": "customer+competitor",
                 "comparable": "none", "line": None, "reason": "private; no periodic filings"},
            ],
        }
    ],
}  # fmt: skip


def _quarter(end: str) -> str:
    return f"Q{(int(end[5:7]) - 1) // 3 + 1}"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.begin()
    kernel.ensure_metrics(
        [
            {"key": k, "family": "financial", "label": k}
            for k in (
                "fin:revenue",
                "fin:operating_income",
                "segment:revenue",
                "segment:operating_income",
                "segment:break",
            )
        ]
    )
    kernel.ensure_issuer("ACME", list_type="portfolio")
    for ticker in ("PEA", "PEB", "PEC", "PED"):
        kernel.mark_peer(ticker)
    rows: list[dict[str, Any]] = []
    doc_id = 0

    def add(ticker: str, metric: str, end: str, value: float, dims: str = "{}", ccy: str = "USD"):
        nonlocal doc_id
        doc_id += 1
        filed = (dt.date.fromisoformat(end) + dt.timedelta(days=30)).isoformat()
        issuer = kernel.issuer_id(ticker)
        kernel.insert_rows(
            "documents",
            [{"id": doc_id, "issuer_id": issuer, "source": "sec_edgar", "kind": "sec_10q",
              "period_end": end, "filed_at": filed}],
        )  # fmt: skip
        rows.append(
            {"issuer_id": issuer, "metric_key": metric, "period_end": end,
             "period_type": _quarter(end), "dims_json": dims, "value": value, "unit": ccy,
             "currency": ccy, "kind": "reported", "document_id": doc_id, "status": "admitted",
             "captured_at": filed}
        )  # fmt: skip

    cloud = json.dumps({"segment": "Cloud"})
    hosting = json.dumps({"segment": "Hosting"})
    for i, end in enumerate(ENDS):
        add("ACME", "segment:revenue", end, (10 + i) * B, cloud)
        add("ACME", "segment:operating_income", end, (2 + 0.1 * i) * B, cloud)
        add("ACME", "fin:revenue", end, (40 + i) * B)
        add("PEA", "fin:revenue", end, (20 + i) * B)
        add("PEA", "fin:operating_income", end, 5 * B)
        if i >= 2:  # Peb's line starts two quarters late
            add("PEB", "segment:revenue", end, (5 + i) * B, hosting)
            add("PEB", "fin:revenue", end, (20 + i) * B)
        add("PED", "fin:revenue", end, 30 * B)
    for i, end in enumerate(OFFSET):  # a May fiscal year, reporting in EUR
        add("PEC", "fin:revenue", end, (8 + i) * B, ccy="EUR")
    kernel.insert_rows("facts", rows)
    series = [
        ("fx:EURUSD", "PEC", "fx", "2020-01-01", 1.25, "rate", "USD"),
        ("market_cap:PEA", "PEA", "price", AS_OF.isoformat(), 400 * B, "amount", "USD"),
        ("market_cap:PEB", "PEB", "price", AS_OF.isoformat(), 300 * B, "amount", "USD"),
    ]
    kernel.insert_rows(
        "series",
        [
            {"series_key": k, "ticker": t, "kind": kind, "observed_on": day, "value": v,
             "unit": unit, "currency": ccy, "publisher": "test", "captured_at": "2027-01-01"}
            for k, t, kind, day, v, unit, ccy in series
        ],
    )  # fmt: skip
    kernel.commit()
    yield kernel
    kernel.close()


def test_calendar_alignment() -> None:
    assert chain.calendar_quarter("2025-11-30") == "2025-12-31"
    assert chain.calendar_quarter("2026-01-25") == "2025-12-31"  # a 52-week January year
    assert chain.calendar_quarter("2025-08-31") == "2025-09-30"
    assert chain.year_ago("2026-03-31") == "2025-03-31"


def test_trends_compare_the_same_members_both_years_and_convert_currency(
    store: KernelStore,
) -> None:
    acme = chain.parse(MAP)
    segment = acme.segments[0]
    rows = chain.trends(store, acme, segment, {"PEA", "PEB", "PEC"})
    assert [r.quarter for r in rows] == ENDS[-8:]
    first = rows[0]  # 2025-03-31: Peb's year-ago quarter is missing
    assert first.members == ["PEA", "PEC"]
    assert first.left_out == ["PEB: no line a year earlier"]
    last = rows[-1]  # 2026-12-31 against 2025-12-31; Pec's November quarter aligns
    assert last.members == ["PEA", "PEB", "PEC"]
    line = last.figures["line_growth@1"]
    assert line.value == pytest.approx((21 / 17 - 1) * 100)
    # Pec in EUR at 1.25 USD: the same rate both years leaves its growth unchanged
    group = (20 + 11 + 5 + 11 + (8 + 11) * 1.25) / (20 + 7 + 5 + 7 + (8 + 7) * 1.25) - 1
    assert last.figures["group_growth@1"].value == pytest.approx(group * 100)
    share = 21 / (21 + 31 + 16 + 19 * 1.25) * 100
    assert last.figures["set_share@1"].value == pytest.approx(share)
    before = 17 / (17 + 27 + 12 + 15 * 1.25) * 100
    assert last.figures["set_share_change@1"].value == pytest.approx(share - before)
    gap = last.figures["growth_gap@1"].value
    assert line.value is not None and gap == pytest.approx(line.value - group * 100)
    assert last.figures["line_margin@1"].value == pytest.approx(3.1 / 21 * 100)
    assert last.figures["peer_margin_median@1"].why == "too few peers"  # only Pea has one
    # every figure is a cited derived fact whose inputs name their facts and rates
    cite = str(last.figures["group_growth@1"].cite)
    (stored,) = store.facts_by_id([int(cite[3:-1])])
    assert (stored["kind"], stored["metric_key"]) == ("derived", "calc:group_growth")
    assert json.loads(stored["dims_json"]) == {"chain": "Cloud"}
    rates = {i["role"]: i["rate_series_id"] for i in json.loads(stored["inputs_json"])["inputs"]}
    assert rates["PEC:now:line"] is not None and rates["PEA:now:line"] is None
    again = chain.trends(store, acme, segment, {"PEA", "PEB", "PEC"})
    assert again[-1].figures["group_growth@1"].cite == cite  # idempotent: no new fact


def test_compare_lists_partial_and_unavailable_and_needs_three_peers(store: KernelStore) -> None:
    text = chain.compare(store, chain.parse(MAP), AS_OF)
    assert "- Private Co (customer+competitor): unavailable: private; no periodic filings" in text
    assert "partial, not in aggregates: PED fin:revenue (whole company)" in text
    assert "mixed segment" in text
    # price/sales exists for Pea and Peb only, and Peb's line is under half its revenue
    assert "unavailable: too few peers (1 of 3)" in text
    assert "(not in the median)" in text
    assert "Mix-weighted peer price/sales: unavailable: no group has a median" in text


def test_a_small_line_stays_out_of_the_median(store: KernelStore) -> None:
    acme = chain.parse(MAP)
    peers, _ = chain.valuations(store, acme, acme.segments[0], AS_OF, {"PEA", "PEB", "PEC"})
    by = {p.link.ticker: p for p in peers}
    assert by["PEA"].share is None and by["PEA"].in_median  # a whole-company line
    share = by["PEB"].share
    assert share is not None and share.value == pytest.approx(
        sum(5 + i for i in range(8, 12)) / sum(20 + i for i in range(8, 12)) * 100
    )
    assert not by["PEB"].in_median  # under half of its revenue
    assert by["PEA"].figures["price_to_sales"].value == pytest.approx(400 / sum(range(28, 32)))


def test_group_formulas_refuse_mismatched_members() -> None:
    def part(who: str, when: str, value: float) -> calc.Part:
        fact = facts.ResolvedFact(
            1, "X", "fin:revenue", "revenue", "2026-03-31", "Q1", "{}", value, None, "USD",
            "USD", None, "unknown", "unknown", "reported", None, None, None, None, None, None,
            None, None, "single",
        )  # fmt: skip
        return calc.Part(who, when, "line", fact)

    parts = [part("issuer", "now", 10), part("issuer", "year_ago", 8), part("P", "now", 5)]
    assert calc.GROUP_FORMULAS["group_growth@1"][2](parts) == "peer_without_both_years"
    capex = [part("issuer", "now", -30), part("issuer", "year_ago", -20)]
    assert calc.GROUP_FORMULAS["line_growth@1"][2](capex) == pytest.approx(50.0)
    flipped = [part("issuer", "now", 3), part("issuer", "year_ago", -2)]
    assert calc.GROUP_FORMULAS["line_growth@1"][2](flipped) == "sign_change"


def test_peers_never_join_the_loop_or_demote_a_holding(store: KernelStore, tmp_path: Path) -> None:
    store.begin()
    store.mark_peer("ACME")  # a held name keeps its list
    store.commit()
    assert store.portfolio_tickers() == ["ACME"]
    assert loop.covered(store, tmp_path) == ["ACME"]


def test_the_googl_map_binds_every_comparable_link() -> None:
    googl = chain.load("GOOGL")
    assert googl is not None and [s.name for s in googl.segments] == [
        "Advertising", "Google Cloud", "Technical infrastructure",
    ]  # fmt: skip
    links = [k for s in googl.segments for k in s.links]
    assert all(k.ticker and k.line for k in links if k.comparable != "none")
    assert all(k.reason for k in links if k.comparable != "direct")
    none = {k.name for k in links if k.comparable == "none"}
    assert none == {"TikTok (ByteDance)", "OpenAI", "Anthropic"}
    assert {k.ticker for k in links if k.role == "supplier"} == {"TSM", "NVDA", "AVGO"}


def test_peers_json_keys_are_canonical_complete_and_collision_free() -> None:
    """M-67: every key in peers.json is canonical, covered names have >= 3 peers, no self
    references, and known bare London/European collisions are qualified."""
    import json
    from typing import cast

    from kernel import issuers, valuation

    raw = cast(
        dict[str, Any],
        json.loads((Path(__file__).resolve().parents[1] / "peers.json").read_text("utf-8")),
    )
    entries = {k: v for k, v in raw.items() if not k.startswith("_")}
    for key, entry in entries.items():
        comps = cast(list[str], entry["median"] if isinstance(entry, dict) else entry)
        if isinstance(entry, dict):
            curated = cast(dict[str, Any], entry)
            assert (
                set(curated) == {"basis", "median", "shown", "excluded_sectors"}
                and curated["basis"]
            )
            beside = [p["ticker"] for p in curated["shown"]]
            assert all(p["reason"] for p in curated["shown"])
            assert not {key, *comps} & set(beside), f"{key} shows a name that is in its median"
            assert [issuers.kernel_ticker(p) for p in (*comps, *beside)] == [*comps, *beside]
        assert len(set(comps)) == len(comps), f"{key} repeats a peer"
        assert issuers.kernel_ticker(key) == key, f"non-canonical peer key {key}"
        assert len(comps) >= 3, f"{key} has too few peers: {comps}"
        assert key not in comps, f"{key} lists itself as a peer"
    for needed in ("BIRK", "GOOGL", "LVMUY", "MBGL", "RDDT", "TJX", "TWST"):
        assert len(valuation.peers(needed)) >= 3, f"{needed} missing peers"
    assert "AAL" not in valuation.peers("FCX") and "AAL.L" in valuation.peers("FCX")
