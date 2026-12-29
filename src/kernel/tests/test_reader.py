"""The reader: pages render from a tiny database, cites link, writes are same-origin only."""

from __future__ import annotations

import datetime as dt
import hashlib
import http.client
import json
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

from kernel import decisions, lenses, reader, reader_v4
from kernel.store import KernelStore
from kernel.tests.conftest import serve_http

BODY = "## Quarter\n\n- Revenue was **$1.2 billion** [f:1][p:1] and the case is broken [t:case].\n"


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
                "kind": "sec_earnings_filing",
                "sha256": "a" * 64,
                "url": "https://example.com/x.htm",
                "period_end": "2026-09-30",
            }
        ],
    )
    store.insert_rows(
        "passages",
        [
            {
                "id": 1,
                "document_id": 1,
                "kind": "page_text",
                "locator_json": '{"page": 2}',
                "text": "Revenue <b>rose</b> to $1.2 billion.",
            }
        ],
    )
    store.insert_rows(
        "metrics", [{"key": "fin:revenue", "family": "financial", "label": "revenue"}]
    )
    store.insert_rows(
        "facts",
        [
            {
                "id": 1,
                "issuer_id": 1,
                "metric_key": "fin:revenue",
                "period_end": "2026-09-30",
                "period_type": "Q3",
                "value": 1.2e9,
                "unit": "USD",
                "kind": "reported",
                "status": "admitted",
                "document_id": 1,
                "passage_id": 1,
                "locator_json": '{"page": 2}',
            }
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
    store.insert_rows(
        "thesis_checks",
        [
            {
                "issuer_id": 1,
                "checked_at": "2026-11-01",
                "line_key": "case",
                "status": "broken",
                "period_end": "2026-09-30",
                "citations_json": json.dumps({"quarters": []}),
            }
        ],
    )
    store.commit()
    store.blobs.mkdir()
    store.blob("a" * 64).write_text("<script>alert(1)</script>")
    store.close()
    return path


@pytest.fixture
def base(db: Path, tmp_path: Path) -> Iterator[str]:
    with serve_http(lambda port: reader.make_handler(db, tmp_path, "2026-09-30", port)) as url:
        yield url


def _get(url: str) -> tuple[int, str, str]:
    try:
        with urllib.request.urlopen(url) as response:
            return response.status, response.headers["Content-Type"], response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.headers["Content-Type"], error.read().decode()


def test_markdown_links_cites_and_escapes() -> None:
    html = reader.markdown(BODY + "\nA <tag> line [f:9]\n")
    assert "<h3>Quarter</h3>" in html and "<li>" in html
    assert "<strong>$1.2 billion</strong>" in html
    assert "href='/s/f1'" in html and "href='/s/p1'" in html and "href='#t-case'" in html
    assert "&lt;tag&gt;" in html and "<tag>" not in html


def test_markdown_shows_an_estimate_token_as_a_quiet_tag_and_never_as_a_link() -> None:
    body = (
        "## Forward scenarios\n### NPL at 9.0% [e:scenario@FY2028]\n"
        "Scenario: from 7.3% [f:1], NPL hits **9.0%** [e:scenario@FY2028].\n"
        "- Growth of 18.5% [e:estimate@Q4-2026]\n\n"
        "| Case | 9.0% [e:scenario@Y10] |\n| --- | --- |\n| Loss | $3 billion [e:estimate@Q4-2026] |\n"
    )
    scenario = "<span class='k-est' title='Analyst scenario · FY2028'>Scen. · FY2028</span>"
    estimate = (
        "<span class='k-est' title='Analyst forward estimate · Q4-2026'>Est. · Q4-2026</span>"
    )
    outline: list[reader_v4.Heading] = []
    for html in (reader.markdown(body), reader.markdown(body, outline)):
        assert f"<strong>9.0%</strong> {scenario}." in html
        assert f"18.5% {estimate}</li>" in html and f"$3 billion {estimate}</td>" in html
        assert "9.0% Scen. · Y10" in html  # a table head takes no markup
        assert "[e:" not in html and "/s/e" not in html and "href='/s/f1'" in html
    assert [h.text for h in outline] == ["Forward scenarios", "NPL at 9.0% Scen. · FY2028"]
    bare = "<span class='k-est' title='Analyst forward estimate'>Est.</span>"
    assert reader.markdown("Growth of 18.5% [e:estimate].") == f"<p>Growth of 18.5% {bare}.</p>"
    odd = reader.markdown("Growth of 18.5% [e:estimate@'><b>x].")
    assert "Est. · &#x27;&gt;&lt;b&gt;x</span>" in odd and "<b>" not in odd and "[e:" not in odd


def test_a_link_is_made_only_to_a_reader_path_a_page_anchor_or_a_web_address() -> None:
    anchor = reader._anchor  # pyright: ignore[reportPrivateUsage]
    assert anchor("/c/ACME", "Acme") == "<a href='/c/ACME'>Acme</a>"
    assert anchor("#t-case", "t", "class='k-fn'") == "<a class='k-fn' href='#t-case'>t</a>"
    assert anchor("https://x.example/a?b='c'", "x") == (
        "<a href='https://x.example/a?b=&#x27;c&#x27;'>x</a>"
    )
    for refused in (
        None,
        "",
        "javascript:alert(1)",
        " javascript:alert(1)",
        "JaVaScRiPt:alert(1)",
        "data:text/html,x",
        "//evil.example",
        "/\\evil.example",
        "/\t/evil.example",
        "https://x.example/\nSet-Cookie: a=b",
        "file:name#sha256=ab",
        "c/ACME",
    ):
        assert anchor(refused, "label") == "label", refused
    source = reader._source_link  # pyright: ignore[reportPrivateUsage]
    assert source("http://x.example/r") == (
        "<a rel='noreferrer' href='http://x.example/r'>http://x.example/r</a>"
    )
    assert "<a" not in source("file:release.pdf#sha256=ab")


def test_pages_render(base: str) -> None:
    status, _, today = _get(base + "/")
    assert status == 200 and "/c/ACME" in today and "broken" in today
    status, _, company = _get(base + "/c/acme")
    assert status == 200 and "href='/r/1'" in company and "id='t-case'" in company
    assert "$1.2 billion" not in company  # the hub links the report and never repeats its prose
    status, _, report = _get(base + "/r/1")
    assert status == 200 and "href='/s/f1'" in report and "<strong>$1.2 billion</strong>" in report
    status, _, fact = _get(base + "/s/f1")
    assert status == 200 and "1.20B" in fact and "Revenue &lt;b&gt;rose" in fact
    assert f"/b/{'a' * 64}#page=2" in fact
    assert _get(base + "/s/f99")[0] == 404
    assert _get(base + "/c/NOPE")[0] == 404
    assert _get(base + "/a")[0] == 200


def test_bytes_are_shown_not_run(base: str) -> None:
    status, content_type, body = _get(f"{base}/b/{'a' * 64}")
    assert status == 200 and content_type.startswith("text/plain")
    assert body == "<script>alert(1)</script>"
    assert _get(f"{base}/b/{'b' * 64}")[0] == 404


def _post(url: str, data: bytes, origin: str | None, site: str | None = None) -> int:
    request = urllib.request.Request(url, data=data, method="POST")
    if origin:
        request.add_header("Origin", origin)
    if site:
        request.add_header("Sec-Fetch-Site", site)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def test_list_writes_are_same_origin(base: str, db: Path) -> None:
    assert _post(base + "/l/add", b"list=watchlist&ticker=ACME&next=/", base) == 303
    assert _post(base + "/l/add", b"list=watchlist&ticker=EVIL", "https://evil.example") == 403
    assert _get(base + "/j")[0] == 404
    store = KernelStore.open(db)
    assert [r["ticker"] for r in store.owner_list("watchlist")] == ["ACME"]
    store.close()


def test_ask_form_answers_through_the_asker(db: Path, tmp_path: Path) -> None:
    asked: list[tuple[str, str]] = []

    def asker(store: KernelStore, ticker: str, question: str, follow: int | None) -> int | None:
        asked.append((ticker, question))
        return 7

    tools = reader.Tools(ask=asker)
    with serve_http(
        lambda port: reader.make_handler(db, tmp_path, "2026-09-30", port, tools)
    ) as base:
        assert _post(base + "/a", b"ticker=acme&question=How+did+revenue+do", base) == 303
        assert asked == [("ACME", "How did revenue do")]
        assert _post(base + "/a", b"ticker=ACME&question=", base) == 400
        assert "action='/a'" in _get(base + "/c/ACME")[2]


def test_without_an_asker_the_form_says_so(base: str) -> None:
    assert _post(base + "/a", b"ticker=ACME&question=Why", base) == 400


def test_a_refused_newer_draft_is_shown_on_today_and_the_company_page(db: Path) -> None:
    store = KernelStore.open(db)
    detail = {"ticker": "ACME", "period_end": "2026-09-30"}
    failures = [{"reason": "figure_not_in_cited_source", "figure": "$7 <b>"}]
    before = reader.today(store, "2026-06-30", Path(".")) + reader.company(store, "ACME", Path("."))
    assert "refused a newer draft" not in before
    store.begin()
    row = {"job": "readout", "started_at": "2099-01-01T00:00:00+00:00", "status": "refused"}
    store.insert_one("runs", row | {"detail_json": json.dumps(detail | {"failures": failures})})
    store.commit()
    for page in (
        reader.today(store, "2026-06-30", Path(".")),
        reader.company(store, "ACME", Path(".")),
    ):
        assert "refused a newer draft" in page
        assert "figure_not_in_cited_source $7 &lt;b&gt;" in page
    store.close()


def test_coming_prints_show_a_refused_brief_and_decisions_show_their_call(db: Path) -> None:
    store = KernelStore.open(db)
    store.begin()
    store.insert_rows(
        "documents",
        [
            {
                "id": 9,
                "issuer_id": 1,
                "kind": "sec_earnings_filing",
                "sha256": "c" * 64,
                "period_end": "2025-12-31",
                "filed_at": (dt.date.today() - dt.timedelta(days=360)).isoformat(),
            }
        ],
    )
    detail = {
        "ticker": "ACME",
        "period_end": "2026-12-31",
        "failures": [{"reason": "uncited_figure", "figure": "$1"}],
    }
    store.insert_one(
        "runs",
        {
            "job": "pre_earnings_brief",
            "started_at": "x",
            "status": "refused",
            "detail_json": json.dumps(detail),
        },
    )
    store.commit()
    html = reader.today(store, "2026-09-30", Path("."))
    assert "refused" in html and "uncited_figure" in html
    store.close()


def test_k7_pages_and_the_dcf_editor(base: str, db: Path) -> None:
    from kernel import dcf
    from kernel.tests.dcf_synthetic import FCFF

    store = KernelStore.open(db)
    store.begin()
    run = dcf.save(store, "ACME", "fcff", FCFF, on="2026-11-01", source={}, price_cite=None)
    store.commit()
    store.close()
    status, _, series = _get(f"{base}/s/s{run['id']}")
    assert status == 200 and "dcf:ACME:fcff" in series and "not company-reported" in series
    status, _, company = _get(base + "/c/ACME")
    assert status == 200 and "Edit inputs" in company and "reverse DCF" in company
    store = KernelStore.open(db)
    assert len(store.series_keys("ACME", "valuation")) == 0  # the GET computed and wrote nothing
    store.close()
    assert _get(base + "/p")[0] == 200 and _get(base + "/j")[0] == 404
    preview = urllib.request.Request(
        f"{base}/dcf/ACME", data=b"action=preview&in:exit_multiple=99", method="POST"
    )
    preview.add_header("Origin", base)
    with urllib.request.urlopen(preview) as response:
        assert "Preview (not saved)" in response.read().decode()
    assert _post(f"{base}/dcf/ACME", b"action=save&in:exit_multiple=99", base) == 303
    store = KernelStore.open(db)
    latest = dcf.latest(store, "ACME")
    assert latest is not None and latest["id"] != run["id"]
    store.close()


def test_source_pages_render_list_inputs_and_record_cells(db: Path, tmp_path: Path) -> None:
    """Year-to-date derived facts keep a bare list of inputs, and an insider transaction keeps
    one record as its cells; both source pages render (a host smoke test found them crashing)."""
    store = KernelStore.open(db)
    store.begin()
    store.insert_rows(
        "passages",
        [
            {
                "id": 2,
                "document_id": 1,
                "kind": "insider_transaction",
                "locator_json": "{}",
                "text": "Form 4",
                "cells_json": json.dumps({"code": "S", "shares": "600", "owner": "A <b>"}),
            }
        ],
    )
    sec_rows = [{"accn": "0001-26-9", "end": "2026-09-30", "form": "10-Q", "val": 3e9}]
    for ident, formula, inputs in [
        (2, "quarter_from_ytd@1", sec_rows),
        (3, "segment_quarter_from_ytd@1", [{"fact_id": 1}, {"fact_id": 2}]),
    ]:
        store.insert_rows(
            "facts",
            [
                {
                    "id": ident,
                    "issuer_id": 1,
                    "metric_key": "fin:revenue",
                    "period_end": "2026-06-30",
                    "period_type": "Q2",
                    "value": 1.0e9,
                    "unit": "USD",
                    "kind": "derived",
                    "status": "admitted",
                    "formula_id": formula,
                    "inputs_json": json.dumps(inputs),
                }
            ],
        )
    store.commit()
    store.close()
    store = KernelStore.open(db)
    try:
        html = reader.source(store, "f2")
        assert "quarter_from_ytd@1" in html and "0001-26-9" in html
        html = reader.source(store, "f3")
        assert "href='/s/f1'" in html and "href='/s/f2'" in html
        html = reader.source(store, "p2")
        assert "shares" in html and "600" in html and "A &lt;b&gt;" in html
    finally:
        store.close()


def test_a_companyfacts_figure_links_the_filing_it_came_from(db: Path) -> None:
    """The snapshot URL names no one filing; the figure's accession does. Without a usable
    accession the snapshot stays the source."""
    snapshot = "https://data.sec.gov/api/xbrl/companyfacts/CIK0000012345.json"
    filing = "https://www.sec.gov/Archives/edgar/data/12345/000001234526000009/0000012345-26-000009-index.htm"
    store = KernelStore.open(db)
    store.begin()
    store.insert_rows("documents", [{
        "id": 2, "issuer_id": 1, "kind": "sec_companyfacts_snapshot", "source": "sec_xbrl",
        "url": snapshot, "fetched_at": "2026-12-01T00:00:00+00:00",
    }])  # fmt: skip
    locators = [
        {"accn": "0000012345-26-000009", "form": "10-Q", "filed": "2026-10-30"},
        {"form": "10-Q"},
        {"accn": "'><script>"},
    ]
    store.insert_rows("facts", [
        {
            "id": 10 + i, "issuer_id": 1, "metric_key": "fin:revenue", "period_end": "2026-09-30",
            "period_type": "Q3", "value": 1.2e9, "unit": "USD", "kind": "reported",
            "status": "admitted", "document_id": 2, "locator_json": json.dumps(locator),
        }
        for i, locator in enumerate(locators)
    ])  # fmt: skip
    store.commit()
    exact = reader.source(store, "f10")
    assert f"href='{filing}'" in exact and snapshot not in exact
    assert "0000012345-26-000009</dd>" in exact and "2026-10-30</dd>" in exact
    for token in ("f11", "f12", "d2"):
        html = reader.source(store, token)
        assert f"href='{snapshot}'" in html and "-index.htm" not in html
    assert "https://example.com/x.htm" in reader.source(store, "f1")  # its own document
    store.close()


def _queues(db: Path) -> tuple[list[int], list[int]]:
    """Two unexplained trades, two red-team challenges and four alerts (two old) on file."""
    store = KernelStore.open(db)
    fills = [
        {"type": "buy", "ticker": "ACME", "date": "2026-11-03", "amount": 12_500.0},
        {"type": "sell", "ticker": "BETA", "date": "2026-11-04", "amount": 4_000.0},
    ]
    decisions.from_fills(store, fills)
    trades = sorted(int(r["id"]) for r in store.decisions(status="needs_why"))
    attack = {
        "lens": "shared_factor",
        "title": "One <driver>",
        "attack": "Both names depend on one ad market [p:1].",
        "question": "What share depends on it?",
        "proposed_change": "Add a break rule.",
        "severity": "high",
    }
    asked = lenses.record_items(
        store, "ACME", [attack, attack | {"lens": "missed_upside"}], None, "2026-11"
    )
    now = dt.datetime.now(dt.UTC)
    store.begin()
    store.insert_rows(
        "alerts",
        [
            {
                "id": ident,
                "issuer_id": store.issuer_id(ticker),
                "kind": f"disclosure:{kind}",
                "body": f"Alert <{ident}> [p:1]. [q:2026-09-30]",
                "created_at": (now - dt.timedelta(days=age)).isoformat(timespec="seconds"),
            }
            for ident, ticker, kind, age in (
                (1, "ACME", "item_removed", 1),
                (2, "ACME", "non_answer_rise", 1),
                (3, "BETA", "non_answer_rise", 1),
                (4, "BETA", "item_removed", 100),
                (5, "BETA", "metric_relabeled", 1),  # a cut kind: never shown
            )
        ],
    )
    store.commit()
    store.close()
    return trades, asked


def test_triage_lists_the_three_queues_and_the_header_counts_them(base: str, db: Path) -> None:
    status, _, empty = _get(base + "/triage")
    assert status == 200 and "Every trade has a reason." in empty and "No open alert." in empty
    assert "No open challenge." in empty and "<a href='/triage'>Triage</a>" in empty
    trades, asked = _queues(db)
    page = _get(base + "/triage")[2]
    assert "Triage <span class='k-pill k-pill-warn'>8</span>" in page and "8 open" in page
    assert "Triage <span class='k-pill k-pill-warn'>8</span>" in _get(base + "/")[2]
    assert "$12,500" in page and "2026-11-03" in page and "href='/c/BETA'" in page
    for ident in trades:
        assert f"action='/decision/{ident}/explain'" in page
        assert f"action='/decision/{ident}/archive'" in page
    for ident in asked:
        assert f"action='/redteam/{ident}/respond'" in page
    assert "shared factor" in page and "One &lt;driver&gt;" in page and "href='/s/p1'" in page
    assert "Alert &lt;1&gt;" in page and "Alert &lt;5&gt;" not in page and "[q:" not in page
    assert "Dismiss all for ACME" in page and "Dismiss older than 180 days" in page
    assert "action='/alert/1/dismiss'" in page and "name='next' value='/triage'" in page


def test_triage_explains_and_archives_trades(base: str, db: Path) -> None:
    (bought, sold), _ = _queues(db)
    why = b"note=Ad+share+grows%3B+wrong+if+it+falls+twice"
    assert _post(f"{base}/decision/{bought}/explain", why, "https://evil.example") == 403
    assert _post(f"{base}/decision/{bought}/explain", b"note=+", base) == 400
    assert _post(f"{base}/decision/{bought}/explain", why, base) == 303
    assert _post(f"{base}/decision/{bought}/explain", why, base) == 400  # a stale page
    assert _post(f"{base}/decision/{bought}/archive", b"", base) == 400
    assert _post(f"{base}/decision/{sold}/erase", b"", base) == 400
    assert _post(f"{base}/decision/{sold}/archive", b"", base) == 303
    store = KernelStore.open(db)
    rows = {int(r["id"]): r for r in store.decisions(ids=[bought, sold])}
    assert (rows[bought]["status"], rows[sold]["status"]) == ("active", "archived")
    assert str(rows[bought]["notes"]).count("wrong if it falls twice") == 1
    store.close()
    assert "Every trade has a reason." in _get(base + "/triage")[2]


def test_triage_answers_red_team_challenges(base: str, db: Path) -> None:
    _, (first, second) = _queues(db)
    assert _post(f"{base}/redteam/{first}/respond", b"action=refute", base) == 400  # no reason
    assert _post(f"{base}/redteam/{first}/respond", b"action=defer", base) == 303
    assert _get(base + "/triage")[2].count("value='defer'") == 1  # only the other one can wait
    assert _post(f"{base}/redteam/{first}/respond", b"action=defer", base) == 400
    said = b"action=refute&note=Exposure+is+small"
    assert _post(f"{base}/redteam/{first}/respond", said, base) == 303
    assert _post(f"{base}/redteam/{second}/respond", b"action=accept", base) == 303
    assert _post(f"{base}/redteam/{second}/other", b"action=accept", base) == 400
    store = KernelStore.open(db)
    rows = {int(r["id"]): r for r in store.journal(ids=[first, second])}
    assert {str(r["status"]) for r in rows.values()} == {"resolved"}
    assert json.loads(rows[first]["detail_json"])["response_note"] == "Exposure is small"
    assert any(r["action"] == "hold" for r in store.decisions(status="active"))
    store.close()


def test_triage_dismisses_alerts_in_bulk(base: str, db: Path) -> None:
    _queues(db)

    def still_open() -> set[int]:
        store = KernelStore.open(db)
        try:
            return {int(r["id"]) for r in store.alerts()}
        finally:
            store.close()

    url = base + "/alerts/dismiss"
    for refused in (b"", b"ticker=&kind=", b"ticker=ZZZZ", b"older_than_days=soon"):
        assert _post(url, refused, base) == 400
    assert _post(url, b"ticker=ACME", "https://evil.example") == 403
    assert still_open() == {1, 2, 3, 4, 5}
    assert _post(url, b"older_than_days=90", base) == 303 and still_open() == {1, 2, 3, 5}
    assert _post(url, b"ticker=ACME&kind=disclosure%3Aitem_removed", base) == 303
    assert still_open() == {2, 3, 5}
    assert _post(url, b"kind=disclosure%3Anon_answer_rise", base) == 303 and still_open() == {5}
    assert _post(url, b"ticker=BETA", base) == 303 and still_open() == set()


def test_cash_rows_have_no_company_link() -> None:
    assert "href" not in reader.holding_link("CUR:USD")
    assert "href='/c/ACME'" in reader.holding_link("ACME")


def test_latest_readout_uses_newest_period_over_higher_id(db: Path, tmp_path: Path) -> None:
    store = KernelStore.open(db)
    try:
        store.insert_rows(
            "artifacts",
            [
                {
                    "id": 2,
                    "issuer_id": 1,
                    "kind": "post_earnings_readout",
                    "period_end": "2026-06-30",
                    "body_md": "### Quarter\nBackfilled Q2 prose.\n",
                    "citations_json": "{}",
                    "input_sha256": "y",
                    "verification": "gate-v11",
                    "created_at": "2026-12-15T00:00:00+00:00",
                }
            ],
        )
        store.commit()
        today_html = reader.today(store, "2026-09-30", tmp_path)
        assert "2026-09-30" in today_html
        assert "2026-06-30" not in today_html
        company_html = reader.company(store, "ACME", tmp_path)
        for page in (today_html, company_html):  # the newest quarter is the latest readout
            assert "href='/r/1'" in page
        assert "<a href='/r/1' title='Post-earnings readout, Sep 30, 2026'>Post</a>" in company_html
        assert "Backfilled Q2 prose." not in company_html
        assert "<td data-href='/r/2'>" in company_html  # June has its own column
        assert company_html.index("href='/r/2'") < company_html.index("<td data-href='/r/1'>")
        store.insert_one(
            "artifacts",
            {"issuer_id": 1, "kind": "post_earnings_readout", "period_end": "2025-06-30",
             "body_md": "Old.", "citations_json": "{}", "input_sha256": "z", "verification": "v",
             "created_at": "2026-12-16T00:00:00+00:00"},
        )  # fmt: skip
        store.commit()
        older = reader.company(store, "ACME", tmp_path).split("Older &amp; other reports", 1)[1]
        assert "href='/r/3'>Post-earnings readout · Jun 30, 2025</a>" in older
        assert "href='/s/f1'" in reader.artifact_page(store, 1, tmp_path)
    finally:
        store.close()


# --- who may ask, who may write, and what stored bytes may do -------------------------------------


def _asked_as(base: str, host: str, path: str = "/healthz") -> int:
    """The status of a GET that names ``host``, whatever address it is sent to."""
    conn = http.client.HTTPConnection(base.removeprefix("http://"), timeout=5)
    try:
        conn.request("GET", path, headers={"Host": host})
        return conn.getresponse().status
    finally:
        conn.close()


def test_a_page_is_served_only_to_a_name_of_this_reader(
    db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(reader.PRIVATE_ORIGIN_ENV, "https://host.example.ts.net")
    with serve_http(lambda port: reader.make_handler(db, tmp_path, "2026-09-30", port)) as base:
        port = base.rsplit(":", 1)[1]
        for host in (
            *("127.0.0.1", "localhost", "[::1]", "LocalHost"),
            *(f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"),
            *("host.example.ts.net", "host.example.ts.net:443"),
        ):
            assert _asked_as(base, host) == 200, host
        for host in (
            *("evil.example", f"evil.example:{port}", "localhost.evil.example", "127.0.0.1.nip.io"),
            *("localhost:1", "localhost:x", "[::1", "::1", "", "a@localhost", "localhost/x"),
            *("other.example.ts.net", f"host.example.ts.net:{port}", "10.0.0.5"),
        ):
            for path in ("/", "/healthz", f"/b/{'a' * 64}"):
                assert _asked_as(base, host, path) == 403, host
    monkeypatch.delenv(reader.PRIVATE_ORIGIN_ENV)
    with serve_http(lambda port: reader.make_handler(db, tmp_path, "2026-09-30", port)) as base:
        assert _asked_as(base, "host.example.ts.net") == 403


def test_a_write_must_name_this_readers_origin(base: str, db: Path) -> None:
    note = b"list=watchlist&ticker=ACME&next=/"
    for origin, site in (
        (None, None),
        (None, "same-site"),  # another machine of the tailnet
        (None, "same-origin"),
        ("null", "same-origin"),
        ("https://evil.example", "same-site"),
        (base.replace("127.0.0.1", "127.0.0.1.evil.example"), None),
        (base, "cross-site"),
    ):
        assert _post(base + "/l/add", note, origin, site) == 403, (origin, site)
    store = KernelStore.open(db)
    assert store.owner_list("watchlist") == []
    store.close()
    assert _post(base + "/l/add", note, base, "same-origin") == 303


def test_stored_bytes_run_nothing_and_only_a_pdf_or_a_picture_keeps_its_type(
    base: str, db: Path
) -> None:
    script = b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"
    text = "text/plain; charset=utf-8"
    cases = (
        ("https://x.example/a.svg", script, text),
        ("https://x.example/a.xhtml", script, text),
        ("https://x.example/a.html", script, text),
        ("https://x.example/a.xml", script, text),
        ("https://x.example/a.js", script, text),
        ("https://x.example/a.unknown", script, text),
        ("https://x.example/svg?name=a.png", script, text),
        ("", script, text),
        ("https://x.example/a.txt", b"plain", "text/plain"),
        ("https://x.example/a.pdf?v=2", b"%PDF-1", "application/pdf"),
        ("file:deck.pdf#sha256=ab", b"%PDF-1", "application/pdf"),
        ("https://x.example/download/7", b"%PDF-1", "application/pdf"),
        ("https://x.example/a.png", b"png", "image/png"),
        ("https://x.example/a.jpg", b"jpg", "image/jpeg"),
        ("https://x.example/a.webp", b"webp", "image/webp"),
        ("https://x.example/a.gif", b"gif", "image/gif"),
    )
    store = KernelStore.open(db)
    shas: list[str] = []
    for n, (url, body, _) in enumerate(cases):
        body += str(n).encode()
        shas.append(hashlib.sha256(body).hexdigest())
        store.insert_one("documents", {"issuer_id": 1, "url": url, "sha256": shas[-1]})
        store.blob(shas[-1]).write_bytes(body)
    store.commit()
    store.close()
    for sha, (url, body, expected) in zip(shas, cases, strict=True):
        with urllib.request.urlopen(f"{base}/b/{sha}") as response:
            assert response.read().startswith(body)
            assert response.headers["Content-Type"] == expected, url
            assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_a_stored_office_file_is_a_download(base: str, db: Path) -> None:
    zipped, old = b"PK\x03\x04sheet", b"\xd0\xcf\x11\xe0book"
    script = b"<html><script>alert(1)</script></html>"
    cases = (
        ("https://x.example/q3/model.xlsx?v=2", zipped, "model.xlsx"),
        ("https://x.example/Q3%20deck.pptx", zipped, "Q3_20deck.pptx"),
        ("https://x.example/book.xls", old, "book.xls"),
        ("https://x.example/download/7", zipped, "7"),  # the bytes say what it is
        ("https://x.example/page.html", zipped, "page.html"),
        ("", zipped, "document"),
        ("https://x.example/error.xlsx", script, "error.xlsx"),
        ("https://x.example/page.html", script, None),
        ("https://x.example/a.svg", script, None),
    )
    store = KernelStore.open(db)
    shas: list[str] = []
    for n, (url, body, _) in enumerate(cases):
        body += str(n).encode()
        shas.append(hashlib.sha256(body).hexdigest())
        store.insert_one("documents", {"issuer_id": 1, "url": url, "sha256": shas[-1]})
        store.blob(shas[-1]).write_bytes(body)
    store.commit()
    store.close()
    for sha, (url, body, name) in zip(shas, cases, strict=True):
        with urllib.request.urlopen(f"{base}/b/{sha}") as response:
            assert response.read().startswith(body)
            sent = (response.headers["Content-Type"], response.headers["Content-Disposition"])
            assert response.headers["X-Content-Type-Options"] == "nosniff"
        if name is None:
            assert sent == ("text/plain; charset=utf-8", "inline"), url
        else:
            assert sent == ("application/octet-stream", f'attachment; filename="{name}"'), url
