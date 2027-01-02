"""Owner fact overrides, local IR files, the Form 4 ten-percent owner and the protected window
on ``dcf assume``. Synthetic data only."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import urllib.error
import urllib.request
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest

from kernel import __main__ as cli
from kernel import acquire, calc, extract, facts, insiders, loop, reader
from kernel.store import KernelStore
from kernel.tests.conftest import serve_http

FACT: dict[str, Any] = {
    "issuer_id": 1,
    "metric_key": "fin:revenue",
    "period_end": "2026-09-30",
    "period_type": "Q3",
    "dims_json": "[]",
    "value": 100.0,
    "unit": "USD",
    "currency": "USD",
    "kind": "reported",
    "document_id": 1,
    "extractor": "synthetic",
    "captured_at": "2026-10-30T00:00:00",
    "status": "admitted",
}
BODY = (
    "## What changed\n"
    "Revenue rose 12% on cloud demand [f:1].\n"
    "- Margins held at **31%** despite hiring.\n"
    "## Risks\n"
    "Capex guidance doubled.\n"
)


def _fact(fact_id: int, **overrides: Any) -> dict[str, Any]:
    return {**FACT, "id": fact_id, **overrides}


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "k.db"
    store = KernelStore.create(path)
    store.begin()
    store.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    store.insert_rows(
        "documents",
        [
            {
                "id": 1,
                "issuer_id": 1,
                "kind": "sec_10q",
                "source": "sec_xbrl",
                "filed_at": "2026-10-30",
            },
            {"id": 2, "issuer_id": 1, "kind": "fmp", "source": "fmp", "filed_at": "2026-11-02"},
        ],
    )
    store.insert_rows(
        "metrics",
        [{"key": "fin:revenue", "issuer_id": None, "family": "financial", "label": "revenue"}],
    )
    store.insert_rows(
        "facts",
        [
            _fact(1, value=100.0),
            _fact(2, value=104.0, document_id=2),  # vendor: loses to the issuer filing
            _fact(3, value=101.0, status="candidate"),  # never admitted
        ],
    )
    store.insert_rows(
        "artifacts",
        [
            {
                "id": 1,
                "issuer_id": 1,
                "kind": "post_earnings_readout",
                "period_end": "2026-09-30",
                "body_md": BODY,
                "citations_json": "{}",
                "input_sha256": "x",
                "verification": "gate-v4",
                "created_at": "2026-11-01T00:00:00+00:00",
            }
        ],
    )
    store.commit()
    store.close()
    return path


@contextmanager
def _serve(db: Path, root: Path) -> Generator[str]:
    with serve_http(lambda port: reader.make_handler(db, root, "2026-09-30", port)) as url:
        yield url


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def _call(url: str, data: bytes | None = None, ctype: str | None = None) -> tuple[int, str, str]:
    request = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
    request.add_header("Origin", url.split("/", 3)[0] + "//" + url.split("/", 3)[2])
    if ctype:
        request.add_header("Content-Type", ctype)
    try:
        with urllib.request.build_opener(_NoRedirect).open(request) as response:
            return response.status, response.read().decode(), response.headers.get("Location", "")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode(), error.headers.get("Location", "")


def _resolved(db: Path) -> facts.ResolvedFact:
    store = KernelStore.open(db)
    try:
        return facts.get(store, "ACME", ["fin:revenue"], periods=["2026-09-30"]).facts[0]
    finally:
        store.close()


# --- 1. owner fact overrides ------------------------------------------------------------


def test_the_resolver_honours_an_owner_pick_and_reject(db: Path) -> None:
    assert _resolved(db).fact_id == 1 and _resolved(db).policy_version == "resolve-v2.3"
    store = KernelStore.open(db)
    with pytest.raises(ValueError, match="reason"):
        facts.override(store, 2, "pick", "  ")
    facts.override(store, 2, "pick", "the filing table is misread")
    store.close()
    picked = _resolved(db)
    assert (picked.fact_id, picked.value) == (2, 104.0)
    assert picked.override is not None and "misread" in picked.override
    assert [a.fact_id for a in picked.alternates] == [1]
    store = KernelStore.open(db)
    facts.override(store, 3, "pick", "the candidate is the right figure")  # never admitted
    store.close()
    again = _resolved(db)
    assert again.fact_id == 3  # one pick per group: the newer pick wins, the older retires
    store = KernelStore.open(db)
    assert [r["status"] for r in store.fact_decisions(1)] == ["retired", "active"]
    facts.override(store, 3, "clear", "back to policy")
    facts.override(store, 1, "reject", "wrong period")
    as_of = facts.get(store, "ACME", ["fin:revenue"], as_of="2026-11-01T00:00:00").facts[0]
    values = [r["value"] for r in store.facts_by_id([1, 2, 3])]
    store.close()
    assert as_of.fact_id == 1  # a decision made after as_of is not yet known
    rejected = _resolved(db)
    assert rejected.fact_id == 2 and rejected.rejected == (1,)
    assert rejected.agreement == "single"  # a rejected fact does not make a conflict
    assert values == [100.0, 104.0, 101.0]  # facts never change: decisions sit beside them


def test_cli_override_and_the_fact_page_control(
    db: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["facts", "override", "--db", str(db), "--fact", "2", "--action", "pick"]
    assert cli.main([*argv, "--reason", "synthetic reason"]) == 0
    assert json.loads(capsys.readouterr().out)["action"] == "pick"
    assert cli.main(["facts", "override", "--db", str(db), "--fact", "99", "--action",
                     "reject", "--reason", "x"]) == 4  # fmt: skip
    with _serve(db, tmp_path) as base:
        status, page, _ = _call(base + "/s/f1")
        assert status == 200 and "Pick this fact" in page and "Reject this fact" in page
        status, page, _ = _call(base + "/s/f2")
        assert "picked" in page and "synthetic reason" in page and "Clear the decision" in page
        form = urlencode({"action": "reject", "reason": "vendor rounding"}).encode()
        status, _, where = _call(base + "/fact/2/override", form)
        assert (status, where) == (303, "/s/f2")
        status, page, _ = _call(base + "/fact/2/override", urlencode({"action": "pick"}).encode())
        assert status == 400 and "reason" in page
        company = _call(base + "/c/ACME")[1]
        assert "Fact decisions (2)" in company and "vendor rounding" in company
    assert _resolved(db).fact_id == 1 and _resolved(db).rejected == (2,)


def test_a_carried_legacy_override_is_history_only(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    store.insert_rows("issuers", [{"id": 1, "ticker": "GOOGL"}])
    store.insert_rows(
        "metrics",
        [
            {"key": "kpi:GOOGL:cloud_revenue", "issuer_id": 1, "family": "kpi", "label": "Cloud revenue"},
            {"key": "kpi:GOOGL:search_revenue", "issuer_id": 1, "family": "kpi", "label": "Search & other revenue"},
        ],
    )  # fmt: skip
    store.insert_rows(
        "facts",
        [
            _fact(1, issuer_id=1, metric_key="kpi:GOOGL:cloud_revenue", value=2_000e6,
                  document_id=None),
            _fact(2, issuer_id=1, metric_key="kpi:GOOGL:search_revenue", value=9_100e6,
                  document_id=None),
        ],
    )  # fmt: skip
    store.commit()
    store.begin()
    store.insert_one(
        "fact_decisions",
        {"issuer_id": 1, "period_end": "2026-09-30", "period_type": "Q3",
         "action": "legacy_replace", "unit": "USD", "rationale": "vendor split was wrong",
         "status": "active", "decided_by": "owner", "decided_at": "2026-10-01T10:00:00",
         "payload_json": json.dumps({"legacy_ticker": "GOOG", "compare": []}),
         "legacy_ref": "fact_overrides:1"},
    )  # fmt: skip
    store.commit()
    (row,) = store.fact_decisions(1)
    assert store.fact_decision_by_legacy_ref("fact_overrides:1") is not None
    assert row["action"] == "legacy_replace"
    # A carried record is history: it never changes what the resolver returns.
    found = facts.get(store, "GOOGL", ["kpi:GOOGL:search_revenue"]).facts[0]
    assert (found.fact_id, found.override) == (2, None)
    store.close()


# --- 3. core ratios --------------------------------------------------------------------------


def _series_row(key: str, kind: str, detail: dict[str, Any]) -> dict[str, Any]:
    return {
        "series_key": key,
        "ticker": "ACME",
        "kind": kind,
        "observed_on": "2026-10-30",
        "publisher": "synthetic",
        "captured_at": "2026-10-30T00:00:00",
        "detail_json": json.dumps(detail),
    }


def _reported(
    tmp_path: Path,
    lines: dict[str, float],
    *,
    sector: str | None = "Technology",
    engine: str = "fcff",
) -> KernelStore:
    store = KernelStore.create(tmp_path / "ratios.db")
    store.begin()
    store.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    store.add_series(
        [
            _series_row("multiples:ACME", "valuation", {"sector": sector}),
            _series_row(f"dcf:ACME:{engine}", "dcf", {"engine": engine}),
        ]
    )
    store.ensure_metrics(
        [{"key": f"fin:{line}", "family": "financial", "label": line} for line in lines]
    )
    store.insert_rows(
        "facts",
        [
            _fact(n, metric_key=f"fin:{line}", value=value, document_id=None)
            for n, (line, value) in enumerate(lines.items(), start=1)
        ],
    )
    store.commit()
    return store


def _state_gross_profit(store: KernelStore, value: float) -> None:
    store.ensure_metrics([{"key": "fin:gross_profit", "family": "financial", "label": "gp"}])
    store.insert_rows(
        "facts", [_fact(50, metric_key="fin:gross_profit", value=value, document_id=None)]
    )
    store.commit()


def _ratio(store: KernelStore, formula_id: str) -> float | str:
    got = calc.derive(store, "ACME", formula_id, "2026-09-30", "Q3")
    return got.reason if isinstance(got, calc.Failure) else got[1].value


def test_gross_margin_uses_cost_of_revenue_only_when_no_gross_profit_is_stated(
    tmp_path: Path,
) -> None:
    store = _reported(tmp_path, {"revenue": 200.0, "cost_of_revenue": 80.0})
    assert _ratio(store, "gross_margin@1") == pytest.approx(60.0)
    (margin,) = facts.get(store, "ACME", ["calc:gross_margin"]).facts
    inputs = json.loads(margin.inputs or "{}")["inputs"]
    assert [i["role"] for i in inputs] == ["cost_of_revenue", "denominator"]
    _state_gross_profit(store, 110.0)
    assert _ratio(store, "gross_margin@1") == pytest.approx(55.0)  # the stated line wins
    (margin,) = facts.get(store, "ACME", ["calc:gross_margin"]).facts
    assert margin.value == pytest.approx(55.0)  # and replaces the figure from cost of revenue
    store.close()


@pytest.mark.parametrize(
    ("lines", "reason"),
    [
        ({"revenue": 200.0}, "no_numerator"),
        ({"cost_of_revenue": 80.0}, "no_denominator"),
        ({"revenue": 200.0, "cost_of_revenue": -80.0}, "nonpositive_cost_of_revenue"),
    ],
)
def test_gross_margin_without_its_inputs_is_unavailable(
    tmp_path: Path, lines: dict[str, float], reason: str
) -> None:
    store = _reported(tmp_path, lines)
    assert _ratio(store, "gross_margin@1") == reason
    store.close()


@pytest.mark.parametrize(
    ("sector", "engine", "reason"),
    [
        ("Financial Services", "fcff", "credit_or_financial_business"),
        ("Consumer Cyclical", "meli_sotp", "credit_or_financial_business"),  # a credit book
        (None, "fintech_sotp", "credit_or_financial_business"),
        (None, "fcff", "business_type_unknown"),  # never assumed not to lend
    ],
)
def test_a_lender_gets_no_margin_from_cost_of_revenue_and_no_cash_conversion(
    tmp_path: Path, sector: str | None, engine: str, reason: str
) -> None:
    lines = {"revenue": 200.0, "cost_of_revenue": 80.0, "net_income": 20.0}
    store = _reported(
        tmp_path, lines | {"net_cash_from_operating": 90.0}, sector=sector, engine=engine
    )
    for withheld in ("gross_margin@1", "ex_items@1:gross_margin@1", "ocf_to_net_income@1"):
        assert _ratio(store, withheld) == reason
    assert _ratio(store, "net_margin@1") == pytest.approx(10.0)
    _state_gross_profit(store, 90.0)
    assert _ratio(store, "gross_margin@1") == pytest.approx(45.0)  # its own stated line
    store.close()


def test_cash_conversion_and_tax_rate_are_unavailable_over_a_loss(tmp_path: Path) -> None:
    lines = {"net_income": -5.0, "net_cash_from_operating": 10.0}
    store = _reported(tmp_path, lines | {"income_before_tax": -4.0, "income_tax_expense": 1})
    assert _ratio(store, "ocf_to_net_income@1") == "nonpositive_denominator"
    assert _ratio(store, "effective_tax_rate@1") == "nonpositive_denominator"
    store.close()


# --- 4. Form 4 ten-percent owner -----------------------------------------------------------

FORM4 = b"""<?xml version="1.0"?>
<ownershipDocument>
  <issuer><issuerCik>0000000001</issuerCik></issuer>
  <reportingOwner>
    <reportingOwnerId><rptOwnerName>Fund Example LP</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship>%s</reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <securityTitle><value>Common Stock</value></securityTitle>
      <transactionDate><value>2026-11-02</value></transactionDate>
      <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
      <transactionAmounts><transactionShares><value>1000</value></transactionShares>
        <transactionPricePerShare><value>10</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
      <postTransactionAmounts><sharesOwnedFollowingTransaction><value>9000</value>
      </sharesOwnedFollowingTransaction></postTransactionAmounts>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
</ownershipDocument>"""


@pytest.mark.parametrize(
    ("flags", "title", "floor"),
    [
        (b"<isTenPercentOwner>1</isTenPercentOwner>", "10% owner", 0.6),
        (b"<isDirector>1</isDirector><isTenPercentOwner>true</isTenPercentOwner>",
         "Director, 10% owner", 0.4),  # legacy: a director floor first
        (b"<isOfficer>1</isOfficer>", "Officer", 0.5),
    ],
)  # fmt: skip
def test_form4_relationship_flags_set_the_role_floor(
    tmp_path: Path, flags: bytes, title: str, floor: float
) -> None:
    (row,) = extract.form4_rows(FORM4 % flags, document_id=1)
    assert json.loads(row["cells_json"])["title"] == title
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    got = acquire.store_bytes(
        store, ticker="ACME", source="sec_edgar", kind=extract.FORM4_KIND,
        url="https://www.sec.gov/x/form4.xml", content=FORM4 % flags, period_end="2026-11-02",
    )  # fmt: skip
    assert got.document_id is not None
    extract.document(store, got.document_id)
    store.commit()
    (signal,) = insiders.signals(store, "ACME", today=dt.date(2026, 11, 20))
    store.close()
    size = min(1.0, math.log10(10_000) / 8.0)
    assert signal["signal_strength"] == pytest.approx(floor * size, abs=1e-4)


# --- 5. protected window on dcf assume -------------------------------------------------------


def test_dcf_assume_refuses_in_the_protected_window(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def protected(now: dt.datetime) -> bool:
        return True

    monkeypatch.setattr(loop, "protected", protected)

    def never(*args: object, **kwargs: object) -> object:
        raise AssertionError("no LLM call in the protected window")

    monkeypatch.setattr(cli.dcf_assume, "propose", never)
    assert cli.main(["dcf", "assume", "--db", str(db), "--ticker", "ACME"]) == 4
    said = capsys.readouterr().err
    assert "protected LLM window" in said
    assert "03:55-05:05 PT every day" in said and "19:55-23:35 PT on day 1 of the month" in said


@pytest.mark.parametrize(
    ("day", "clock", "closed"),
    [
        (2, "03:54", False), (2, "03:55", True), (2, "05:04", True), (2, "05:05", False),
        (1, "19:54", False), (1, "19:55", True), (1, "23:34", True), (1, "23:35", False),
        (2, "20:00", False),
    ],
)  # fmt: skip
def test_the_refusal_names_the_hours_the_code_uses(day: int, clock: str, closed: bool) -> None:
    now = dt.datetime.fromisoformat(f"2026-12-{day:02d}T{clock}")
    assert loop.protected(now) is closed


# --- 6. local issuer files -----------------------------------------------------------------

DECK = b"<html><body><h1>Acme Q3 deck</h1><p>Cloud revenue rose to a record.</p></body></html>"


def test_acquire_file_keeps_a_named_hashed_local_document(
    db: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = tmp_path / "private-folder"
    folder.mkdir()
    deck = folder / "acme-q3-deck.html"
    deck.write_bytes(DECK)
    argv = ["acquire", "--db", str(db), "--ticker", "ACME", "--file", str(deck)]
    assert cli.main([*argv, "--kind", "ir_presentation", "--period-end", "2026-09-30"]) == 0
    done = json.loads(capsys.readouterr().out)
    assert done["extract"]["status"] == "extracted"
    store = KernelStore.open(db)
    (doc,) = store.documents_by_id([done["acquire"]["document_id"]])
    digest = hashlib.sha256(DECK).hexdigest()
    assert doc["url"] == f"file:acme-q3-deck.html#sha256={digest}" and doc["sha256"] == digest
    assert doc["source_path"] == "acme-q3-deck.html" and "private-folder" not in str(dict(doc))
    assert (doc["source"], doc["kind"], doc["period_end"]) == (
        "ir_doc",
        "ir_presentation",
        "2026-09-30",
    )
    assert store.blob(digest).read_bytes() == DECK
    store.begin()
    again = acquire.local_file(
        store, ticker="ACME", name="copy.html", content=DECK, kind="ir_presentation",
        period_end="2026-09-30",
    )  # fmt: skip
    store.commit()
    store.close()
    assert again.reused and again.document_id == doc["id"]  # same bytes, one document


def _upload(base: str, name: str, data: bytes, kind: str, period: str) -> tuple[int, str, str]:
    edge = "kernel-test-boundary"
    parts = [
        f'--{edge}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n".encode()
        + data
        + b"\r\n"
    ]
    for field, value in (("kind", kind), ("period_end", period)):
        parts.append(
            f'--{edge}\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n{value}\r\n'.encode()
        )
    body = b"".join(parts) + f"--{edge}--\r\n".encode()
    return _call(base + "/c/ACME/upload", body, f"multipart/form-data; boundary={edge}")


def test_the_company_page_uploads_an_issuer_document(db: Path, tmp_path: Path) -> None:
    with _serve(db, tmp_path) as base:
        page = _call(base + "/c/ACME")[1]
        assert "Add the document" in page and "ir_presentation" in page
        status, _, where = _upload(base, "deck.html", DECK, "ir_presentation", "2026-09-30")
        assert status == 303 and where.startswith("/s/d")
        shown = _call(base + where)[1]
        assert "file:deck.html#sha256=" in shown and "Cloud revenue rose" in shown
        assert _upload(base, "deck.html", DECK, "not_a_kind", "2026-09-30")[0] == 400
        assert _upload(base, "deck.html", DECK, "ir_presentation", "Q3")[0] == 400
        assert _upload(base, "deck.html", b"", "ir_presentation", "2026-09-30")[0] == 400


def test_basis_and_fx_lanes_do_not_collide_or_contaminate_gaap(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "lanes.db")
    store.begin()
    store.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    store.ensure_metrics(
        [{"key": "fin:operating_income", "family": "financial", "label": "operating_income"}]
    )
    store.insert_rows(
        "facts",
        [
            _fact(
                1,
                metric_key="fin:operating_income",
                value=100.0,
                basis="gaap",
                captured_at="2026-10-20T00:00:00Z",
                document_id=None,
            ),
            # Non-GAAP captured LATER must never overwrite GAAP or trigger a conflict.
            _fact(
                2,
                metric_key="fin:operating_income",
                value=145.0,
                basis="non_gaap",
                captured_at="2026-10-25T00:00:00Z",
                document_id=None,
            ),
            _fact(
                3,
                metric_key="fin:operating_income",
                value=108.0,
                basis="gaap_constant_currency",
                captured_at="2026-10-26T00:00:00Z",
                document_id=None,
            ),
        ],
    )
    store.commit()
    try:
        # Default get() returns canonical GAAP + reported with no conflict.
        default = facts.get(store, "ACME", ["fin:operating_income"]).facts
        assert len(default) == 1
        assert default[0].value == 100.0
        assert default[0].agreement == "single"
        assert default[0].fx_basis == "reported"

        # Explicit basis="non_gaap" retrieves the Non-GAAP lane cleanly.
        ng = facts.get(store, "ACME", ["fin:operating_income"], basis="non_gaap").facts
        assert len(ng) == 1 and ng[0].value == 145.0 and ng[0].agreement == "single"

        # Explicit basis="all" + fx_basis="all" exposes all three lanes cleanly, GAAP first.
        both = facts.get(store, "ACME", ["fin:operating_income"], basis="all", fx_basis="all").facts
        assert [(f.value, f.basis, f.fx_basis, f.agreement) for f in both] == [
            (100.0, "gaap", "reported", "single"),
            (108.0, "gaap_constant_currency", "constant_currency", "single"),
            (145.0, "non_gaap", "reported", "single"),
        ]
    finally:
        store.close()
