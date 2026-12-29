"""Kernel P3: acquire, extract and calc.derive, offline, on payloads shaped like real sources."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import requests

from kernel import __main__ as cli
from kernel import acquire, artifacts, calc, extract, facts, roster
from kernel.store import KernelStore
from kernel.tests.test_ir_docs import public_site


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    yield kernel
    kernel.close()


def _entry(
    start: str | None, end: str, val: float, form: str, filed: str, **extra: Any
) -> dict[str, Any]:
    row: dict[str, Any] = {"end": end, "val": val, "form": form, "filed": filed, "accn": filed}
    if start:
        row["start"] = start
    row.update(extra)
    return row


def _payload() -> dict[str, Any]:
    usd = "USD"
    return {
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        usd: [
                            _entry("2025-01-01", "2025-12-31", 400, "10-K", "2026-02-01", fp="FY"),
                            _entry("2025-07-01", "2025-09-30", 100, "10-Q", "2025-10-30"),
                            # restated in a later 10-Q's comparative column
                            _entry("2025-07-01", "2025-09-30", 98, "10-Q", "2026-10-30"),
                            _entry("2026-07-01", "2026-09-30", 120, "10-Q", "2026-10-30"),
                            _entry("2026-07-01", "2026-09-30", 999, "DEF 14A", "2027-03-01"),
                        ]
                    }
                },
                "NetCashProvidedByUsedInOperatingActivities": {
                    "units": {
                        usd: [
                            _entry("2026-01-01", "2026-03-31", 10, "10-Q", "2026-04-30"),
                            _entry("2026-01-01", "2026-06-30", 25, "10-Q", "2026-07-30"),
                            _entry("2026-01-01", "2026-09-30", 45, "10-Q", "2026-10-30"),
                            _entry("2025-01-01", "2025-09-30", 30, "10-Q", "2025-10-30"),
                            _entry("2025-01-01", "2025-12-31", 50, "10-K", "2026-02-01", fp="FY"),
                        ]
                    }
                },
                "EarningsPerShareDiluted": {
                    "units": {
                        "USD/shares": [
                            _entry("2025-01-01", "2025-09-30", 9.0, "10-Q", "2025-10-30"),
                            _entry("2025-01-01", "2025-12-31", 12.0, "10-K", "2026-02-01"),
                        ]
                    }
                },
                "Assets": {"units": {usd: [_entry(None, "2025-12-31", 900, "10-K", "2026-02-01")]}},
            }
        }
    }


def _rows() -> dict[tuple[str, str, str], list[dict[str, Any]]]:
    out: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for row in extract.companyfacts_rows(_payload(), issuer_id=1, document_id=1, captured_at="t"):
        out.setdefault((row["metric_key"], row["period_end"], row["period_type"]), []).append(row)
    return out


def test_companyfacts_periods_restatements_and_ytd_quarters() -> None:
    rows = _rows()
    q3 = rows["fin:revenue", "2026-09-30", "Q3"]
    assert [(r["value"], r["status"], r["basis"]) for r in q3] == [(120.0, "admitted", "GAAP")]
    restated = rows["fin:revenue", "2025-09-30", "Q3"]
    assert [(r["value"], r["status"], r["reason_code"]) for r in restated] == [
        (98.0, "admitted", None),
        (100.0, "superseded", "restated_in_later_filing"),
    ]
    assert rows["fin:revenue", "2025-12-31", "FY"][0]["value"] == 400.0
    assert rows["fin:total_assets", "2025-12-31", "Q4"][0]["value"] == 900.0  # FYE instant
    # Cash flow is year-to-date in 10-Qs: Q2 = 6M - 3M, Q3 = 9M - 6M, Q4 = FY - 9M.
    ocf = {
        key[1:]: (r["value"], r["kind"], r["formula_id"])
        for key, found in rows.items()
        if key[0] == "fin:net_cash_from_operating"
        for r in found
    }
    assert ocf["2026-06-30", "Q2"] == (15.0, "derived", "quarter_from_ytd@1")
    assert ocf["2026-09-30", "Q3"] == (20.0, "derived", "quarter_from_ytd@1")
    assert ocf["2025-12-31", "Q4"] == (20.0, "derived", "quarter_from_ytd@1")
    assert ocf["2026-03-31", "Q1"] == (10.0, "reported", None)
    # Per-share values never subtract (FY EPS - 9M EPS is not Q4 EPS).
    assert not any(key[0] == "fin:eps_diluted" and key[2] == "Q4" for key in rows)


TRANSCRIPT = """Acme Corp Q3 2026 Call

Jane Roe, Director, Investor Relations

Thank you. Welcome to the call.

John Smith, CEO

Revenue grew 12% this quarter.
..............................................................................
Ann Lee
Chief Financial Officer, Acme Corp.
Margin was 30%.
Operator:    Your first question comes from Bob Ray.
Bob Ray:    How is demand?
"""


def test_transcript_turns_cover_three_speaker_layouts() -> None:
    speakers = [(t.speaker, t.title) for t in extract.turns(TRANSCRIPT)]
    assert speakers == [
        (None, None),
        ("Jane Roe", "Director, Investor Relations"),
        ("John Smith", "CEO"),
        ("Ann Lee", "Chief Financial Officer, Acme Corp."),
        ("Operator", None),
        ("Bob Ray", None),
    ]
    one_word = "\n \n".join(
        [
            "Thanks.",
            "MARIA",
            "SILVA:",
            "Growth",
            "was",
            "41%",
            "this",
            "quarter.",
            "OPERATOR:",
            "Next.",
        ]
    )
    assert [t.speaker for t in extract.turns(one_word)] == [None, "MARIA SILVA", "OPERATOR"]
    rows = extract.transcript_rows(TRANSCRIPT, document_id=7)
    roles = {r["speaker"]: json.loads(r["locator_json"])["speaker_role"] for r in rows}
    assert roles["John Smith"] == "management" and roles["Operator"] == "operator"


def test_a_rung_added_to_the_ladder_tops_up_a_stored_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = _payload()
    payload["facts"]["us-gaap"]["NetIncomeLossAvailableToCommonStockholdersBasic"] = {
        "units": {"USD": [_entry("2026-07-01", "2026-09-30", 7, "10-Q", "2026-10-30")]}
    }
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    got = acquire.store_bytes(
        store, ticker="ACME", source="sec_xbrl", kind="sec_companyfacts_snapshot",
        url="https://data.sec.gov/x", content=json.dumps(payload).encode(), period_end=None,
    )  # fmt: skip
    assert got.document_id is not None
    ladders = extract.ladders()
    for line in ladders:
        line["rungs"] = [r for r in line["rungs"] if "AvailableToCommon" not in r[1]]
    monkeypatch.setattr(extract, "ladders", lambda: ladders)
    first = extract.document(store, got.document_id).facts
    monkeypatch.undo()
    assert facts.get(store, "ACME", ["fin:net_income"]).facts == []
    added = extract.document(store, got.document_id)
    assert (added.status, added.facts) == ("extracted", 1)  # only the new rung's line
    assert extract.document(store, got.document_id).status == "reused"
    (income,) = facts.get(store, "ACME", ["fin:net_income"]).facts
    assert (income.value, income.period_end, first > 0) == (7.0, "2026-09-30", True)
    store.close()


def test_a_lender_s_revenue_is_its_total_net_of_interest_expense() -> None:
    payload = _payload()
    concepts = payload["facts"]["us-gaap"]
    concepts.pop("Revenues", None)
    for tag, value in (
        ("RevenueFromContractWithCustomerExcludingAssessedTax", 163),
        ("RevenuesNetOfInterestExpense", 1385),
    ):
        concepts[tag] = {
            "units": {"USD": [_entry("2026-07-01", "2026-09-30", value, "10-Q", "2026-10-30")]}
        }
    rows = extract.companyfacts_rows(payload, issuer_id=1, document_id=1, captured_at="2026-11-01")
    found = [r for r in rows if (r["metric_key"], r["period_end"]) == ("fin:revenue", "2026-09-30")]
    assert [r["value"] for r in found] == [1385.0]


def test_a_filer_without_an_annual_report_uses_its_stated_fiscal_year_end(
    tmp_path: Path,
) -> None:
    quarterly = {
        "facts": {
            "us-gaap": {
                "Revenues": {"units": {"USD": [
                    _entry("2026-07-01", "2026-09-30", 120, "10-Q", "2026-11-10", fp="Q3"),
                    _entry("2025-07-01", "2025-09-30", 110, "10-Q", "2026-11-10", fp="Q3"),
                    _entry("2025-01-01", "2025-12-31", 430, "S-4", "2026-03-01")]}},
            }
        }
    }  # fmt: skip
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    got = acquire.store_bytes(
        store, ticker="NEWCO", source="sec_xbrl", kind="sec_companyfacts_snapshot",
        url="https://data.sec.gov/x", content=json.dumps(quarterly).encode(),
        period_end="2026-09-30",
    )  # fmt: skip
    assert got.document_id is not None
    unknown = extract.document(store, got.document_id)
    assert (unknown.status, unknown.reason) == ("failed", "no_ladder_facts")
    store.set_fiscal_year_end(store.ensure_issuer("NEWCO"), "1231")
    stated = extract.document(store, got.document_id)
    assert (stated.status, stated.facts) == ("extracted", 2)
    store.commit()
    revenue = facts.get(store, "NEWCO", ["fin:revenue"]).facts
    assert sorted((f.period_end, f.value) for f in revenue) == [
        ("2025-09-30", 110.0),
        ("2026-09-30", 120.0),
    ]
    store.close()


def test_acquire_extract_calc_and_gate_without_network(tmp_path: Path) -> None:
    db = tmp_path / "k.db"
    store = KernelStore.create(db)
    store.begin()
    content = json.dumps(_payload()).encode()
    first = acquire.store_bytes(
        store,
        ticker="ACME",
        source="sec_xbrl",
        kind="sec_companyfacts_snapshot",
        url="https://data.sec.gov/x",
        content=content,
        period_end="2026-09-30",
    )
    again = acquire.store_bytes(
        store,
        ticker="ACME",
        source="sec_xbrl",
        kind="sec_companyfacts_snapshot",
        url="https://data.sec.gov/x",
        content=content,
        period_end="2026-09-30",
    )
    assert first.status == "acquired" and again.reused and again.document_id == first.document_id
    assert first.document_id is not None
    done = extract.document(store, first.document_id)
    assert done.status == "extracted" and done.facts > 0
    assert extract.document(store, first.document_id).status == "reused"
    release = acquire.store_bytes(
        store,
        ticker="ACME",
        source="ir_doc",
        kind="ir_press_release",
        url="https://ir.acme/q3.html",
        period_end="2026-09-30",
        content=b"<html><script>x()</script><p>Revenue grew 22% to $120.</p></html>",
    )
    assert release.document_id is not None
    assert extract.document(store, release.document_id).passages == 1
    store.commit()
    coverage = {row["document_kind"]: row["extraction_status"] for row in store.coverage(1)}
    assert coverage == {"sec_companyfacts_snapshot": "extracted", "ir_press_release": "extracted"}

    got = calc.derive(store, "ACME", "revenue_yoy@1", "2026-09-30", "Q3")
    assert not isinstance(got, calc.Failure)
    fact_id, derivation = got
    assert derivation.value == pytest.approx((120 / 98 - 1) * 100)  # restated base
    store.close()
    store = KernelStore.open(db)  # the derived fact persisted
    again_id = calc.derive(store, "ACME", "revenue_yoy@1", "2026-09-30", "Q3")
    assert not isinstance(again_id, calc.Failure) and again_id[0] == fact_id
    resolved = facts.get(store, "ACME", ["fin:revenue"], periods=["2025-09-30"]).facts
    assert [f.value for f in resolved] == [98.0]

    body = (
        f"Revenue grew 22.4% [f:{fact_id}], per the 10-Q. The release says revenue grew 22% [p:1]."
    )
    failures, _ = artifacts.check(store, body)
    assert failures == []
    store.close()


def test_sec_contact_goes_only_to_sec(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(acquire.SEC_CONTACT_ENV, "owner contact")
    assert acquire.user_agent("https://data.sec.gov/api/x") == "owner contact"
    assert acquire.user_agent("https://www.sec.gov/files/x") == "owner contact"
    assert acquire.user_agent("https://s21.q4cdn.com/x.pdf") == acquire.DEFAULT_USER_AGENT
    assert acquire.user_agent("https://notsec.gov.example/x") == acquire.DEFAULT_USER_AGENT
    monkeypatch.delenv(acquire.SEC_CONTACT_ENV)
    with pytest.raises(acquire.SecContactMissing):
        acquire.user_agent("https://data.sec.gov/api/x")


def test_capex_reported_only_as_software_payments_is_capital_expenditure() -> None:
    """An issuer whose only investing capex line is PaymentsForSoftware still has capex, so
    its free cash flow margin has a numerator; a PP&E line wins where both exist."""
    usd = "USD"
    payload = {
        "facts": {
            "us-gaap": {
                "Revenues": {"units": {usd: [
                    _entry("2025-01-01", "2025-12-31", 400, "10-K", "2026-02-01", fp="FY")]}},
                "PaymentsForSoftware": {"units": {usd: [
                    _entry("2026-07-01", "2026-09-30", 7, "10-Q", "2026-10-30"),
                    _entry("2025-07-01", "2025-09-30", 6, "10-Q", "2025-10-30")]}},
                "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {usd: [
                    _entry("2025-07-01", "2025-09-30", 9, "10-Q", "2025-10-30")]}},
            }
        }
    }  # fmt: skip
    got = {
        (row["period_end"], row["raw_label"]): row["value"]
        for row in extract.companyfacts_rows(payload, issuer_id=1, document_id=1, captured_at="t")
        if row["metric_key"] == "fin:capital_expenditure"
    }
    assert got == {
        ("2026-09-30", "us-gaap:PaymentsForSoftware"): -7.0,
        ("2025-09-30", "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment"): -9.0,
    }


def _carried(store: KernelStore, ticker: str, body: bytes, url: str) -> int:
    """A legacy-style row: hash and URL on record, bytes never kept."""
    made = store.insert_one(
        "documents",
        {
            "issuer_id": store.ensure_issuer(ticker),
            "source": "ir_doc",
            "kind": "legacy:ir_pdf",
            "url": url,
            "sha256": hashlib.sha256(body).hexdigest(),
            "byte_size": 1,
            "fetch_status": "ok",
        },
    )
    store.commit()
    return made


def test_restore_bytes_keeps_only_a_file_that_hashes_to_the_stored_sha(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    good, replaced, down = b"the original file", b"the issuer swapped it", b"never served"
    ids = {
        "good": _carried(store, "AAA", good, "https://ir.example.com/good.pdf"),
        "swapped": _carried(store, "AAA", good + b"!", "https://ir.example.com/swapped.pdf"),
        "down": _carried(store, "BBB", down, "https://ir.example.com/down.pdf"),
    }
    served = {
        "https://ir.example.com/good.pdf": good,
        "https://ir.example.com/swapped.pdf": replaced,
    }

    def fetch(url: str) -> bytes:
        if url not in served:
            response = requests.Response()
            response.status_code = 404
            raise requests.HTTPError(response=response)
        return served[url]

    before = [dict(r) for r in store.conn.execute("SELECT * FROM documents ORDER BY id")]
    done = acquire.restore_bytes(store, fetch=fetch)
    assert (done["candidates"], done["stored"], done["bytes"]) == (3, 1, len(good))
    reasons = {f["document_id"]: f for f in done["failed"]}
    assert reasons[ids["swapped"]]["reason"] == "sha_mismatch"
    assert reasons[ids["swapped"]]["fetched_sha256"] == hashlib.sha256(replaced).hexdigest()
    assert reasons[ids["down"]]["reason"] == "http_404"
    assert store.blob(hashlib.sha256(good).hexdigest()).read_bytes() == good
    assert not store.blob(hashlib.sha256(replaced).hexdigest()).exists()
    after = [dict(r) for r in store.conn.execute("SELECT * FROM documents ORDER BY id")]
    changed = {a["id"]: {k for k in a if a[k] != b[k]} for a, b in zip(after, before, strict=True)}
    assert changed == {
        ids["good"]: {"bytes_status", "byte_size"},
        ids["swapped"]: set(),
        ids["down"]: set(),
    }
    again = acquire.restore_bytes(store, fetch=fetch)  # kept files are skipped
    assert (again["candidates"], again["stored"]) == (2, 0)
    store.close()


def test_restore_bytes_refuses_non_http_and_private_addresses(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    _carried(store, "AAA", b"a", "http://127.0.0.1:7421/secret")
    _carried(store, "AAA", b"b", "http://localhost/secret")
    _carried(store, "AAA", b"c", "http://10.0.0.5/secret")
    done = acquire.restore_bytes(store)  # the real fetcher refuses before any request is sent
    assert done["stored"] == 0
    assert [f["reason"] for f in done["failed"]] == ["private_address"] * 3
    with pytest.raises(ValueError, match="not_http"):
        acquire._fetch_public("file:///etc/passwd")  # pyright: ignore[reportPrivateUsage]
    store.close()


def test_companyfacts_is_fetched_only_after_a_new_xbrl_filing_or_a_day(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    hour = dt.timedelta(hours=1)
    clock = dt.datetime.now(dt.UTC)
    accepted, asked = [clock - 60 * hour], list[str]()

    def fake_get(url: str) -> bytes:
        asked.append(url.split("/")[-2])
        if "companyfacts" in url:
            return json.dumps(_payload()).encode()
        if broken:
            raise requests.ConnectionError("reset")
        stamps = [f"{t:%Y-%m-%dT%H:%M:%S}.000Z" for t in accepted]
        recent = {"isXBRL": [1 for _ in stamps], "acceptanceDateTime": stamps}
        return json.dumps({"filings": {"recent": recent}}).encode()

    def sync(checked: dt.datetime | None = None) -> str:
        if checked is not None:
            stamp = checked.isoformat(timespec="seconds")
            store.conn.execute("UPDATE coverage SET checked_at = ?", (stamp,))
        asked.clear()
        got = acquire.sec_sync(
            store, ticker="ACME", period_end="2026-09-30", cik="1", if_filed=True
        )
        if got.document_id is not None:
            extract.document(store, got.document_id)
        return got.status

    broken = False
    monkeypatch.setattr(acquire, "_get", fake_get)
    assert sync() == "acquired"
    assert sync() == "unchanged" and asked == ["submissions"]
    assert sync(clock - 21 * hour) == "reused" and "companyfacts" in asked  # once a day anyway
    assert sync() == "unchanged"  # that daily read counts as the last check
    accepted.append(clock - 5 * hour)  # filed before the last check, but SEC may add facts late
    assert sync() == "reused"
    accepted.pop()
    broken = True
    assert sync() == "reused"  # the index cannot tell, so the facts are read
    acquire.sec_sync(store, ticker="ACME", period_end="2026-09-30", cik="1")
    assert asked[-1] == "companyfacts"  # an explicit request always fetches


def test_one_issuers_steps_share_the_sec_index_and_a_failed_fetch_is_not_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers: list[bytes | None] = [None, b"{}", b"{}", b"{}"]

    def fake_get(url: str) -> bytes:
        got = answers.pop(0)
        if got is None:
            raise requests.ConnectionError("reset")
        return got

    monkeypatch.setattr(acquire, "_get", fake_get)
    with acquire.one_index():
        with pytest.raises(requests.ConnectionError):
            acquire.submissions_index("1")
        assert acquire.submissions_index("1") is acquire.submissions_index("0000000001")
        assert len(answers) == 2
        acquire.submissions_index("2")  # another issuer has its own
    acquire.submissions_index("1")  # outside the block nothing is shared
    assert answers == []


def _stock_pay(year: float, nine_months: float) -> dict[tuple[str, str], dict[str, Any]]:
    """BIRK-shaped stock pay: an earlier year filed as a deduction, then ``year`` and the
    ``nine_months`` inside it."""
    entries = [
        _entry("2023-10-01", "2024-09-30", -65_393, "20-F", "2024-12-18", fp="FY"),
        _entry("2024-10-01", "2025-09-30", year, "20-F", "2025-12-18", fp="FY"),
        _entry("2024-10-01", "2025-06-30", nine_months, "6-K", "2025-08-14"),
    ]
    tag = {"AdjustmentsForSharebasedPayments": {"units": {"EUR": entries}}}
    rows = extract.companyfacts_rows(
        {"facts": {"ifrs-full": tag}}, issuer_id=1, document_id=1, captured_at="t"
    )
    return {(r["period_end"], r["period_type"]): r for r in rows}


def test_stock_pay_filed_as_a_deduction_is_a_positive_expense() -> None:
    rows = _stock_pay(-40_000, -18_085)
    year = rows["2024-09-30", "FY"]
    assert (year["value"], year["status"]) == (65_393.0, "admitted")
    assert year["raw_value_text"] == "-65393"  # the filed text stays
    fourth = rows["2025-09-30", "Q4"]  # both spans filed as deductions: one basis
    assert (fourth["value"], fourth["status"]) == (21_915.0, "admitted")
    assert fourth["raw_value_text"] == "-40000 - -18085"


@pytest.mark.parametrize(
    ("year", "value", "reason"),
    [
        (-3_591, 0.0, "opposite_sign_spans"),  # BIRK: never a quarter of -7,182
        (3_000, -591.0, "negative_quarter_from_ytd"),
    ],
)
def test_stock_pay_that_does_not_subtract_is_a_candidate(
    year: float, value: float, reason: str
) -> None:
    fourth = _stock_pay(year, 3_591)["2025-09-30", "Q4"]
    assert (fourth["value"], fourth["status"], fourth["reason_code"]) == (
        value,
        "candidate",
        reason,
    )


def _year_and_nine_months(year: float, nine_months: float) -> dict[str, Any]:
    entries = [
        _entry("2025-01-01", "2025-09-30", nine_months, "10-Q", "2025-10-30"),
        _entry("2025-01-01", "2025-12-31", year, "10-K", "2026-02-01", fp="FY"),
    ]
    return {"units": {"USD": entries}}


def test_a_net_accretion_gain_keeps_its_sign() -> None:
    """Depreciation net of accretion can be negative, so its line is no ``magnitude``."""
    tag = {"DepreciationAmortizationAndAccretionNet": _year_and_nine_months(-10, 30)}
    rows = extract.companyfacts_rows(
        {"facts": {"us-gaap": tag}}, issuer_id=1, document_id=1, captured_at="t"
    )
    got = {r["period_type"]: (r["value"], r["status"]) for r in rows}
    assert (got["FY"], got["Q4"]) == ((-10.0, "admitted"), (-40.0, "admitted"))


def test_a_refused_quarter_leaves_its_place_to_the_next_tag() -> None:
    concepts = {
        "Revenues": _year_and_nine_months(280, 300),
        "SalesRevenueNet": _year_and_nine_months(410, 300),
        "NetIncomeLoss": _year_and_nine_months(-10, 30),
    }
    rows = extract.companyfacts_rows(
        {"facts": {"us-gaap": concepts}}, issuer_id=1, document_id=1, captured_at="t"
    )
    fourth = [
        (r["metric_key"], r["value"], r["status"], r["reason_code"])
        for r in rows
        if r["period_type"] == "Q4"
    ]
    assert fourth == [
        ("fin:revenue", -20.0, "candidate", "revenue_not_positive"),
        ("fin:revenue", 110.0, "admitted", None),
        ("fin:net_income", -40.0, "admitted", None),  # a line that can be negative
    ]


# --- addresses taken from a page or a feed --------------------------------------------------------


def test_a_scraped_link_to_a_private_address_is_a_recorded_failure(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fetch(url: str) -> str | None:
        kind, end = "ir_press_release", "2026-09-30"
        return acquire.fetch(store, ticker="ACME", url=url, kind=kind, period_end=end).reason

    monkeypatch.setattr(acquire, "MAX_BYTES", 100)
    with public_site(monkeypatch) as site:
        site.pages |= {
            "/good": (200, {}, b"release"),
            "/big": (200, {}, b"x" * 101),
            "/go": (302, {"Location": "http://169.254.169.254/latest/meta-data"}, b""),
        }
        assert fetch("http://example.com/good") is None
        assert fetch("http://127.0.0.1:7421/secret") == "fetch_failed:UnsafeURLError"
        assert fetch("http://example.com/go") == "fetch_failed:UnsafeURLError"
        assert fetch("http://example.com/big") == "fetch_failed:OversizeError"
        assert fetch("http://example.com/none") == "fetch_failed:HTTPError"
        with pytest.raises(requests.HTTPError) as missing:
            acquire.get("http://example.com/none")
        assert missing.value.response is not None and missing.value.response.status_code == 404
        assert {address for address, _ in site.dialled} == {"93.184.216.34"}
        _carried(store, "ACME", b"a", "http://example.com/go")
        _carried(store, "ACME", b"b", "http://example.com/big")
        done = acquire.restore_bytes(store)
        assert [f["reason"] for f in done["failed"]] == ["private_address", "too_large"]


def test_only_secs_own_https_address_takes_the_plain_request_with_the_contact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plain: list[tuple[str, str]] = []
    pinned: list[str] = []

    def request(url: str, *, headers: dict[str, str], **_kwargs: object) -> requests.Response:
        plain.append((url, headers["User-Agent"]))
        answer = requests.Response()
        answer.status_code = 200
        answer._content = b"sec"  # pyright: ignore[reportPrivateUsage]
        return answer

    def public(url: str) -> bytes:
        pinned.append(url)
        return b"public"

    monkeypatch.setenv(acquire.SEC_CONTACT_ENV, "Owner owner@example.com")
    monkeypatch.setattr(requests, "get", request)
    monkeypatch.setattr(acquire, "_fetch_public", public)
    assert acquire.get("https://data.sec.gov/submissions/x.json") == b"sec"
    assert plain == [("https://data.sec.gov/submissions/x.json", "Owner owner@example.com")]
    others = ["https://sec.gov.evil.example/x", "https://notsec.gov/x", "http://www.sec.gov/x"]
    assert [acquire.get(url) for url in others] == [b"public"] * 3
    assert pinned == others and len(plain) == 1


def test_the_tracker_address_is_https_or_this_machine_by_its_exact_name() -> None:
    allowed = roster._allowed  # pyright: ignore[reportPrivateUsage]
    for url in ("http://127.0.0.1:8000/a", "http://localhost/a", "http://LOCALHOST:8000/a",
                "http://[::1]:8000/a", "https://tracker.example/a"):  # fmt: skip
        assert allowed(url), url
    for url in ("http://localhost.evil.com/a", "http://127.0.0.1.evil.com/a", "http://[::1/a",
                "http://localhost@evil.com/a", "http://tracker.example/a", "https:///a",
                "file://localhost/etc/passwd", "ftp://localhost/a", ""):  # fmt: skip
        assert not allowed(url), url
    with pytest.raises(roster.TrackerError, match="refused tracker address"):
        roster.fetch("http://localhost.evil.com", "/api/v1/accounts")


def test_a_backslash_never_makes_another_host_secs(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``urlparse`` reads SEC's host in these, and ``requests`` connects to the other one."""
    monkeypatch.setenv(acquire.SEC_CONTACT_ENV, "Owner owner@example.com")

    def plain(url: str, **_kwargs: object) -> requests.Response:
        raise AssertionError(f"plain request to {url}")

    monkeypatch.setattr(requests, "get", plain)
    with public_site(monkeypatch) as site:
        site.pages["/%5C@www.sec.gov/Q3-2026-transcript.pdf"] = (200, {}, b"other")
        for host, scheme in (("169.254.169.254", "https"), ("127.0.0.1", "https")):
            link = f"{scheme}://{host}\\@www.sec.gov/Q3-2026-transcript.pdf"
            got = acquire.fetch(
                store, ticker="ACME", url=link, kind="ir_transcript", period_end="2026-09-30"
            )
            assert got.reason == "fetch_failed:UnsafeURLError"
        assert site.dialled == [] and site.asked == []
        assert acquire.get("http://other.example\\@www.sec.gov/Q3-2026-transcript.pdf") == b"other"
        assert [(host, agent) for host, _, agent in site.asked] == [
            ("other.example", acquire.DEFAULT_USER_AGENT)
        ]


def test_a_redirect_never_takes_the_sec_contact_off_sec(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []
    moved = {
        "https://www.sec.gov/old": "/new",
        "https://www.sec.gov/data": "https://data.sec.gov/new",
        "https://www.sec.gov/away": "https://evil.example/x",
        "https://www.sec.gov/plain": "http://www.sec.gov/new",
        "https://www.sec.gov/inside": "http://169.254.169.254/latest/meta-data",
        "https://www.sec.gov/trick": "https://evil.example\\@www.sec.gov/x",
        "https://www.sec.gov/loop": "/loop",
    }

    def request(
        url: str, *, headers: dict[str, str], timeout: float, allow_redirects: bool
    ) -> requests.Response:
        assert headers["User-Agent"] == "Owner owner@example.com" and not allow_redirects
        asked.append(url)
        answer = requests.Response()
        answer.status_code = 302 if url in moved else 200
        if url in moved:
            answer.headers["Location"] = moved[url]
        answer._content = b"sec"  # pyright: ignore[reportPrivateUsage]
        return answer

    monkeypatch.setenv(acquire.SEC_CONTACT_ENV, "Owner owner@example.com")
    monkeypatch.setattr(requests, "get", request)
    assert acquire.get("https://www.sec.gov/old") == b"sec"
    assert acquire.get("https://www.sec.gov/data") == b"sec"
    assert asked[1::2] == ["https://www.sec.gov/new", "https://data.sec.gov/new"]
    for path in ("away", "plain", "inside", "trick"):
        asked.clear()
        with pytest.raises(requests.exceptions.InvalidURL, match="redirect_left_sec"):
            acquire.get(f"https://www.sec.gov/{path}")
        assert asked == [f"https://www.sec.gov/{path}"]
    with pytest.raises(requests.TooManyRedirects):
        acquire.get("https://www.sec.gov/loop")


@pytest.mark.parametrize(
    "command",
    [
        ["acquire", "--period", "2026-09-30", "--sec"],
        ["acquire", "--period", "2026-09-30", "--url", "https://ir.acme.example/q3.html"],
        ["feeds", "transcripts", "--since", "2026-06-30"],
        ["feeds", "insiders", "--since", "2026-06-30"],
    ],
)
def test_no_command_holds_the_write_lock_while_it_fetches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    db = tmp_path / "k.db"
    kernel = KernelStore.create(db)
    for end in ("2026-06-30", "2026-09-30"):
        acquire.store_bytes(kernel, ticker="ACME", source="ir_doc", kind="ir_press_release",
                            url=f"https://ir.acme.example/{end}", content=end.encode(),
                            period_end=end)  # fmt: skip
    kernel.commit()
    kernel.close()
    recent = {
        "form": ["4", "4"],
        "accessionNumber": ["0001-26-2", "0001-26-1"],
        "primaryDocument": ["b.xml", "a.xml"],
        "filingDate": ["2026-11-02", "2026-11-01"],
        "reportDate": ["2026-11-02", "2026-11-01"],
        "acceptanceDateTime": ["2026-11-02T12:00:00.000Z"] * 2,
    }
    fetched: list[str] = []

    def get(url: str) -> bytes:
        other = sqlite3.connect(db, timeout=0)  # another writer gets the lock at once
        other.execute("BEGIN IMMEDIATE")
        other.close()
        fetched.append(url)
        if "submissions" in url:
            return json.dumps({"fiscalYearEnd": "1231", "filings": {"recent": recent}}).encode()
        if "companyfacts" in url:
            return json.dumps(_payload()).encode()
        return b"<html><p>" + url.encode() + b"</p></html>"

    def cik(ticker: str) -> str:
        return "0000000001"

    monkeypatch.setattr(acquire, "_get", get)
    monkeypatch.setattr(acquire, "cik_for", cik)
    cli.main([*command, "--db", str(db), "--ticker", "ACME"])
    assert fetched and (command[0] == "acquire" or len(fetched) >= 2)  # a fetch after a write
