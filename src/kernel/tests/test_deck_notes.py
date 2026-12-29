"""deck_notes: what a slide deck adds, admitted only when the slide or a blind second read agrees."""

from __future__ import annotations

import datetime as dt
import io
import json
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from pypdf import PdfReader

from kernel import acquire, artifacts, deck_notes, extract, llm, loop
from kernel.store import KernelStore

CASE: dict[str, Any] = json.loads(
    (Path(deck_notes.__file__).parent / "evals" / "deck_notes.json").read_text("utf-8")
)
END = "2026-09-30"
NOON = dt.datetime(2026, 11, 5, 12, 0)


def pdf(pages: Sequence[Sequence[str]]) -> bytes:
    """A text PDF, one page per entry and one printed line per string."""
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>"]  # fmt: skip
    kids: list[str] = []
    for lines in pages:
        shown = " ".join(
            f"({line.replace(chr(40), chr(92) + chr(40)).replace(chr(41), chr(92) + chr(41))}) Tj T*"
            for line in lines
        )
        stream = f"BT /F1 12 Tf 20 TL 72 720 Td {shown} ET".encode("latin-1")
        objects.append(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream))
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 792 792] /Resources "
            b"<< /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % len(objects)
        )
        kids.append(f"{len(objects)} 0 R")
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>".encode()
    out, offsets = b"%PDF-1.4\n", list[int]()
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    table = b"".join(b"%010d 00000 n \n" % at for at in offsets)
    size = len(objects) + 1
    return out + b"xref\n0 %d\n0000000000 65535 f \n%strailer\n<< /Size %d /Root 1 0 R >>\n" % (
        size, table, size) + b"startxref\n%d\n%%%%EOF\n" % len(out)  # fmt: skip


def row(label: str, period: str, value: str, unit: str = "percent", scale: int = 1) -> Any:
    return {"label": label, "period": period, "value": value, "unit": unit, "currency": None,
            "scale": scale}  # fmt: skip


RETENTION = "Net revenue retention by customer size"
TARGET = "We target a free cash flow margin of 20-25% by fiscal 2028."
FIRST: list[dict[str, Any]] = [
    {"pdf_page": 3, "title": "Long-term targets", "kind": "target", "quote": TARGET, "rows": []},
    {"pdf_page": 4, "title": RETENTION, "kind": "metric", "quote": None,
     "rows": [row("Enterprise", "Q3 2025", "118%"), row("Enterprise", "Q3 2026", "121%"),
              row("Small business", "Q3 2025", "97%"), row("Small business", "Q3 2026", "96%")]},
    {"pdf_page": 5, "title": "Changes to our reporting", "kind": "disclosure_change",
     "quote": "We will stop reporting customer count.", "rows": []},
    {"pdf_page": 9, "title": "None", "kind": "claim", "quote": "x", "rows": []},
]  # fmt: skip
SECOND = [
    {"id": 0, "title": RETENTION, "rows": [
        row("", "", "118%"), row("", "", "121%"), row("", "", "97%"), row("", "", "95%")]},
]  # fmt: skip


class Model:
    """Scripted answers; keeps what it was asked."""

    def __init__(self, *answers: object) -> None:
        self.answers = list(answers)
        self.asked: list[tuple[str, tuple[bytes, ...]]] = []

    def __call__(self, prompt: str, ticker: str, documents: Sequence[bytes]) -> str:
        self.asked.append((prompt, tuple(documents)))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, str) else json.dumps(answer)


@pytest.mark.parametrize(
    ("quote", "page", "held"),
    [
        ("We expect modest growth", "\u2022 We ex pect m ode st\ngrowth in 2027", True),
        ("Margin of 12", "Margin of -12.5%", False),
        ("Margin of 12500", "Margin of 12 500", False),  # a number is whole on the page
        ("sales of $12", "sales of $12B", False),
        ("sales of 12", "sales of 12x", False),
        ("sales of 12", "sales of 12%", False),
        ("sales of 12", "sales of 12, up from 11.", True),
        ("25-30% of free cash flow", "about -25-30% of free cash flow", False),
        ("grew 12% in 2026", "grew 13% in 2026", False),
        ("", "anything", False),
        ("$12 million of cash flow", "-$12 million of cash flow", False),  # a sign left out
        ("$12 million of cash flow", "We made $12 million of cash flow", True),
        ("sales of $12", "sales of $12 billion by 2028", False),  # a scale word left out
        ("Margin of 12", "Margin of 12 % and 12", False),
        ("Margin of 12", "Margin of 12.5% and 12", False),
        ("Margin of 12%", "Margin of 12% in 2028", True),
        ("Margin of 12.", "Margin of 12.5% in 2028", False),  # punctuation hides no cut
        ("Margin of 12.", "Margin of 12. Costs fell", True),
        (".5% margin", "a 12.5% margin", False),
        ("30% of sales", "20 to 30% of sales", False),  # half a range
        ("Churn's 2%", "Churn\u2019s 2% now", True),
        ("expect 5% growth", "We do not\nexpect 5% growth", False),  # its denial left outside
        ("We expect 5% growth", "Prices did not rise. We expect 5% growth", True),
        ("We expect 5% growth", "No change to outlook\nWe expect 5% growth", True),
        ("We target ARR of $4.2", "We target ARR of $4.2\nB by 2028", False),  # a unit further on
        ("Margin of 12", "Margin of 12\n%", False),
        ("Margin of 12", "Margin of 12    to 14%", False),
        ("Sales of $4.2", "Sales of $4.2   B", False),
        ("12.5% margin", "We reached a 12.5% margin", True),  # "a" is no currency
        ("$1.2 billion", "about US$1.2 billion", False),
        ("3.5% margin", "Operating -  3.5% margin", False),  # a sign, bound or range padded
        ("5% growth", "<\t\t5% growth", False),
        ("4.2 billion revenue", "$  4.2 billion revenue", False),
        ("30% of sales", "20 -  30% of sales", False),
    ],
)
def test_a_quote_must_be_the_page_words_with_whole_numbers(
    quote: str, page: str, held: bool
) -> None:
    assert deck_notes.quoted(quote, page) is held


@pytest.mark.parametrize(
    ("first", "second", "same"),
    [
        (row("a", "b", "$1.20"), row("", "", "$1.2"), True),
        (row("a", "b", "(2.0)%"), row("", "", "-2.0%"), True),
        (row("a", "b", "(2.0)%"), row("", "", "2.0%"), False),
        (row("a", "b", "25-30%"), row("", "", "25% - 30%"), True),
        (row("a", "b", "25-30%"), row("", "", "25%"), False),
        (row("a", "b", "$12M - $15M"), row("", "", "$12-$15"), True),
        (row("a", "b", "-50% to -70%"), row("", "", "-50% to 70%"), False),
        (row("a", "b", "12"), row("", "", "12%"), False),
        (row("a", "b", ">80", "other"), row("", "", "80", "other"), False),
        (row("a", "b", "$30B+"), row("", "", "$30B+"), True),
        (row("a", "b", "12", "count"), row("", "", "12", "count", 1000), False),
        (row("a", "b", "12", "count"), row("", "", "12", "multiple"), False),
    ],
)
def test_two_reads_agree_on_every_number_sign_unit_and_scale(
    first: dict[str, Any], second: dict[str, Any], same: bool
) -> None:
    assert deck_notes.agreed(first, second) is same


@pytest.mark.parametrize(
    ("first", "second"),
    [("-US$5", "US$5"), ("(CHF 5.0)", "CHF 5.0"), ("-DKK 5", "DKK 5"), ("-\u00a55", "\u00a55"),
     ("kr125", "kr225"), ("$1.2B", "$1.2M"), ("$12M (8%)", "$12M (8%)"), ("Aa3", "Aa3")],
)  # fmt: skip
def test_a_sign_digit_or_scale_word_the_reads_differ_on_drops_the_figure(
    first: str, second: str
) -> None:
    def once(value: str) -> dict[str, Any]:
        return row("Free cash flow", "Q3", value, "currency") | {"currency": "USD"}

    model = Model([FIRST[1] | {"rows": [once(first)]}],
                  [{"id": 0, "title": RETENTION, "rows": [once(second)]}])  # fmt: skip
    assert deck_notes.items("ACME", END, pdf(CASE["pages"]), "c", "r", model)[0] == []


def test_only_what_the_slide_or_a_blind_second_read_confirms_is_admitted() -> None:
    model = Model(FIRST, SECOND)
    kept, counts = deck_notes.items(
        "ACME", END, pdf(CASE["pages"]), CASE["call"], CASE["release"], model
    )
    assert [(i.page, i.check) for i in kept] == [(3, "quote"), (4, "second_read")]
    # the reworded quote and the page that is not there are dropped; so is the figure (96%
    # against 95%) the two reads disagree on
    assert counts == {"returned": 4, "admitted": 2, "read_twice": 1,
                      "rejected": {"bad_page": 1, "quote_not_on_page": 1, "rows_disagree": 1}}  # fmt: skip
    (whole, (deck,)), (again, (pages,)) = model.asked
    assert "<call>\nJane Roe" in whole and deck == pdf(CASE["pages"])
    assert "Small business" in again and "118%" not in again  # it never sees the first values
    assert [RETENTION in t[0] for t in deck_notes.page_texts(pages)] == [True]
    assert deck_notes.note_text(kept[0]) == f'Slide deck: Long-term targets\n"{TARGET}"'
    assert deck_notes.note_text(kept[1]).splitlines()[1:] == [
        "Enterprise (percent) | Q3 2025: 118%; Q3 2026: 121%",
        "Small business (percent) | Q3 2025: 97%",
    ]
    with pytest.raises(llm.LLMError):  # prose instead of a list is a failed read, not "nothing"
        deck_notes.items("ACME", END, pdf(CASE["pages"]), "c", "r", Model("Sorry."))
    assert deck_notes.items("ACME", END, pdf(CASE["pages"]), "c", "r", Model("[]"))[0] == []


def test_a_title_the_text_layer_lacks_is_read_again_and_a_wrong_one_drops_the_item() -> None:
    said = "Margin rose 1.5% on the long term"  # its figures are evidence too
    item = FIRST[0] | {"title": said}
    for title, admitted in ((said, 1), ("Something else", 0), (said.replace("1.5", "15"), 0),
                            (said.replace("1.5", "-1.5"), 0), (f"{said}: update", 1)):  # fmt: skip
        kept, _ = deck_notes.items(
            "ACME", END, pdf(CASE["pages"]), "c", "r", Model([item], [{"id": 0, "title": title}])
        )
        assert len(kept) == admitted


@pytest.fixture
def store(tmp_path: Path) -> KernelStore:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.begin()
    kernel.set_portfolio(["ACME"])
    kernel.commit()
    return kernel


def add(store: KernelStore, kind: str, content: bytes, ticker: str = "ACME") -> int:
    store.begin()
    got = acquire.store_bytes(
        store, ticker=ticker, source="ir_doc", kind=kind, period_end=END, content=content,
        url=f"https://ir.{ticker.lower()}.example/{kind}",
    )  # fmt: skip
    assert got.document_id is not None
    extract.document(store, got.document_id)
    store.commit()
    return got.document_id


def quarter(store: KernelStore, ticker: str = "ACME") -> int:
    """A quarter with its call, release and deck; returns the deck's id."""
    add(store, "ir_transcript", f"{ticker} call.\n\n{CASE['call']}\n".encode(), ticker)
    release = f"<html><p>{ticker}: {CASE['release']}</p></html>"
    add(store, "ir_press_release", release.encode(), ticker)
    return add(store, "ir_presentation", pdf([[ticker], *CASE["pages"][1:]]), ticker)


def reader(store: KernelStore, model: Model, **kw: Any) -> deck_notes.Reader:
    return deck_notes.Reader(store, model, model="fake", now=lambda: NOON, **kw)


def test_a_deck_is_read_once_and_its_notes_are_cited_passages(store: KernelStore) -> None:
    deck = quarter(store)
    before = len(store.passages(document_id=deck))
    model = Model(FIRST, SECOND)
    first = reader(store, model)
    first.read("ACME", END)
    assert [s["status"] for s in first.said] == ["read"]
    again = reader(store, model)
    again.read("ACME", END)
    assert again.said == [] and len(model.asked) == 2
    assert len(store.passages(document_id=deck)) == before + 2  # added, nothing replaced
    issuer = store.issuer_id("ACME")
    assert issuer is not None
    target, retention = deck_notes.evidence(store, issuer, END)
    assert target["kind"] == "target" and TARGET in target["text"]
    (indexed,) = store.conn.execute(
        "SELECT COUNT(*) FROM passages_fts WHERE passages_fts MATCH 'fiscal'"
    ).fetchone()
    assert indexed == 2  # the slide's text and its note

    def failures(sentence: str) -> list[str]:
        return [f.reason for f in artifacts.check(store, sentence)[0]]

    cite = retention["cite"]
    assert failures(f"Management targets a margin of 20-25% {target['cite']}.") == []
    assert failures(f"Enterprise retention rose from 118% to 121% {cite}.") == []
    assert failures(f"Retention was 95% {cite}.") == ["figure_not_in_cited_source"]
    store.close()


def test_a_deck_is_read_under_the_other_date_of_a_52_53_week_quarter(store: KernelStore) -> None:
    quarter(store)
    decks = reader(store, Model(FIRST, SECOND))
    decks.read("ACME", "2026-10-01")  # ``loop.due_periods`` gives one date for both
    assert [s["status"] for s in decks.said] == ["read"]
    store.close()


def test_a_figure_in_two_rows_needs_its_row_named(store: KernelStore) -> None:
    quarter(store)
    both = [
        FIRST[1] | {"rows": [row("Enterprise", "Q3", "97%"), row("Small business", "Q3", "97%")]}
    ]
    second = [{"id": 0, "title": RETENTION, "rows": [row("", "", "97%"), row("", "", "97%")]}]
    reader(store, Model(both, second)).read("ACME", END)
    issuer = store.issuer_id("ACME")
    assert issuer is not None
    ((cite),) = [n["cite"] for n in deck_notes.evidence(store, issuer, END)]
    said = artifacts.check(store, f"Retention was 97% {cite}.")[0]
    assert [f.reason for f in said] == ["table_cell_ambiguous"]
    assert artifacts.check(store, f"Small business retention was 97% {cite}.")[0] == []
    store.close()


def test_a_count_on_a_slide_does_not_support_a_percentage(store: KernelStore) -> None:
    quarter(store)
    rows = [row("Large customers", "Q3 2026", "120", "count")]
    reader(store, Model([FIRST[1] | {"rows": rows}],
                        [{"id": 0, "title": RETENTION, "rows": rows}])).read("ACME", END)  # fmt: skip
    issuer = store.issuer_id("ACME")
    assert issuer is not None
    (cite,) = [n["cite"] for n in deck_notes.evidence(store, issuer, END)]
    assert artifacts.check(store, f"Large customers reached 120 {cite}.")[0] == []
    wrong = artifacts.check(store, f"Large customers reached 120% {cite}.")[0]
    assert [f.reason for f in wrong] == ["figure_not_in_cited_source"]
    store.close()


@pytest.mark.parametrize(
    "figure",
    ["12.5%", "$12,500", "(2.0)%", "-3.5%", "$4.2 billion", "25-30%", "$25M-$30M", "1.5x", "~2%",
     "R$ 1.2 billion", "2.1 pp", "$125B+", "12 to 14%", "2.5 percentage points", "3Q26", "FY28",
     "12\u201114%", "$1.2-1.4 billion", "+2.5 million", "1.25%/year"],
)  # fmt: skip
def test_no_quote_that_cuts_through_a_figure_is_ever_held(figure: str) -> None:
    page = f"Revenue margin reached {figure} by year end."
    start, end = page.index(figure), page.index(figure) + len(figure)
    held = [
        page[i:j]
        for i in range(end)
        for j in range(start + 1, len(page) + 1)
        if (i > start or j < end)
        and any(c.isdigit() for c in page[i:j])
        and deck_notes.quoted(page[i:j], page)
    ]
    assert held == [] and deck_notes.quoted(page, page)


def test_odd_page_text_does_not_stall_the_check() -> None:
    begun = time.monotonic()
    for run in ("-", "(", "$ ", "a", "1", "1-", "1 000 ", "-" + " " * 8, "$" + " " * 8):
        page = f"{run * 20_000} growth of 5% in all"
        assert deck_notes.quoted("growth of 5% in", page)
    assert time.monotonic() - begun < 5


def test_a_deck_waits_for_the_call_and_a_large_one_is_read_in_parts(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    add(store, "ir_press_release", b"<html><p>Acme release.</p></html>")
    add(store, "ir_presentation", pdf(CASE["pages"]))
    early = reader(store, Model())
    early.read("ACME", END)
    assert [s["status"] for s in early.said] == ["waiting_for_call_and_release"]
    add(store, "ir_transcript", b"Acme call.\n\nJane Roe, CFO\n\nA good quarter.\n")
    whole, _ = deck_notes.items("ACME", END, pdf(CASE["pages"]), "c", "r", Model(FIRST, SECOND))
    monkeypatch.setattr(deck_notes, "MAX_PAGES", 3)
    first = [i for i in FIRST if i["pdf_page"] <= 3]
    rest = [i | {"pdf_page": i["pdf_page"] - 3} for i in FIRST if i["pdf_page"] > 3]
    model = Model(first, rest, SECOND)
    big = reader(store, model)
    big.read("ACME", END)
    (said,) = big.said
    assert (said["status"], said["parts"], said["pages_too_large"]) == ("read", 2, 0)
    assert big.left == deck_notes.PER_PASS - 2  # each part counts against the pass
    asked, sent = [p for p, _ in model.asked], [d for _, d in model.asked]
    assert "part 1 of 2 of ACME" in asked[0] and "part 2 of 2 of ACME" in asked[1]
    assert [len(PdfReader(io.BytesIO(d)).pages) for (d,) in sent[:2]] == [3, 3]
    issuer = store.issuer_id("ACME")
    assert issuer is not None
    notes = deck_notes.evidence(store, issuer, END)
    assert len(notes) == said["admitted"] > 0
    assert {n["text"] for n in notes} <= {deck_notes.note_text(i) for i in whole}
    store.close()


@pytest.mark.parametrize(
    ("answers", "left", "after"),
    [
        (["prose"], 5, 4),
        (["[]", "prose"], 5, 3),
        (["[]", "[]", "prose"], 5, 2),
        (["[]", "[]", "[]"], 5, 2),  # a full read costs its parts, failed or not
        (["[]", "[]", "prose"], 2, 0),  # never below zero
    ],
)
def test_a_deck_that_fails_part_way_costs_the_parts_it_started(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch, answers: list[str], left: int, after: int
) -> None:
    quarter(store)
    pages = list(range(1, len(CASE["pages"]) + 1))
    three = [(pages[:2], b"%PDF a"), (pages[2:4], b"%PDF b"), (pages[4:], b"%PDF c")]
    monkeypatch.setattr(deck_notes, "MAX_PAGES", 2)
    monkeypatch.setattr(deck_notes, "parts", lambda *_: three)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    model = Model(*answers)
    decks = reader(store, model, left=left)
    decks.read("ACME", END)
    (said,) = decks.said
    assert said["status"] == ("failed" if "prose" in answers else "read")
    assert (len(model.asked), decks.left) == (len(answers), after)
    store.close()


def test_a_deck_that_fails_before_any_call_costs_one(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    quarter(store)
    monkeypatch.setattr(llm, "MAX_DOCUMENT_BYTES", 10)
    decks = reader(store, Model(), left=5)
    decks.read("ACME", END)
    assert [s["reason"] for s in decks.said] == ["pages_too_large"] and decks.left == 4
    store.close()


def test_a_page_too_large_for_any_request_is_left_out_and_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content = pdf(CASE["pages"])
    one = max(len(deck_notes.subset(content, [n])) for n in range(1, 7))
    monkeypatch.setattr(llm, "MAX_DOCUMENT_BYTES", one)
    held = [n for pages, _ in deck_notes.parts(content, range(1, 7)) for n in pages]
    assert held == [1, 2, 3, 4, 5, 6]  # split down to single pages, in order, none lost
    monkeypatch.setattr(llm, "MAX_DOCUMENT_BYTES", one - 1)
    assert len([n for pages, _ in deck_notes.parts(content, range(1, 7)) for n in pages]) < 6
    _, counts = deck_notes.items("ACME", END, content, "c", "r", Model(*["[]"] * 6))
    assert counts["pages_too_large"] >= 1
    monkeypatch.setattr(llm, "MAX_DOCUMENT_BYTES", 10)
    with pytest.raises(llm.LLMError) as caught:  # no page fits: failed, never "read"
        deck_notes.items("ACME", END, content, "c", "r", Model())
    assert caught.value.reason == "pages_too_large"


def test_the_usage_limit_stops_the_pass_and_two_other_failures_stop_the_deck(
    store: KernelStore,
) -> None:
    quarter(store)
    store.begin()
    store.set_portfolio(["ACME", "BETA"])
    store.commit()
    quarter(store, "BETA")
    limited = reader(store, Model(llm.LLMError("quota")))
    limited.read("ACME", END)
    limited.read("BETA", END)
    assert [(s["ticker"], s["reason"]) for s in limited.said] == [("ACME", "quota")]
    for _ in range(2):  # nor does a Vertex AI outage count against the deck
        reader(store, Model(llm.LLMError("http_503"))).read("ACME", END)
    for _ in range(2):
        reader(store, Model(llm.LLMError("timeout"))).read("ACME", END)
    third = reader(store, Model())
    third.read("ACME", END)
    assert third.said == []
    # an outage is tried once a pass, and a second answer that is not a list is a failed read
    outage = reader(store, Model(llm.LLMError("timeout")))
    outage.read("BETA", END)
    outage.read("BETA", END)
    assert [s["reason"] for s in outage.said] == ["timeout"] and outage.left == 0
    prose = reader(store, Model(FIRST, "I could not read these pages."))
    prose.read("BETA", END)
    assert [(s["status"], s["reason"]) for s in prose.said] == [("failed", "bad_output")]
    protected = deck_notes.Reader(
        store, Model(), model="fake", now=lambda: dt.datetime(2026, 11, 5, 4, 30)
    )
    protected.read("BETA", END)
    assert protected.said == []
    store.close()


def test_a_damaged_or_missing_file_never_stops_the_report(store: KernelStore) -> None:
    quarter(store)
    store.begin()
    store.set_portfolio(["ACME", "BETA"])
    store.commit()
    quarter(store, "BETA")
    for ticker, spoil in (("ACME", b"%PDF-1.4 cut short"), ("BETA", None)):
        issuer = store.issuer_id(ticker)
        assert issuer is not None
        (deck,) = store.documents(issuer_id=issuer, kinds=["ir_presentation"])
        blob = store.blob(str(deck["sha256"]))
        blob.chmod(0o600)
        blob.unlink()
        if spoil is not None:
            blob.write_bytes(spoil)
        broken = reader(store, Model())
        done = loop.write_readout(
            store, ticker, END, _saved([]), model="fake", read_deck=broken.read
        )
        assert done.status == "saved" and broken.said[0]["status"] == "failed"
    store.close()


def test_malformed_answers_drop_an_item_and_never_the_whole_deck() -> None:
    odd: list[Any] = [
        FIRST[0],
        FIRST[1]
        | {"rows": [{"label": "a", "value": 5, "unit": ["percent"], "scale": [1]}, 7, None]},
        FIRST[1] | {"pdf_page": "4"},
        FIRST[1] | {"title": None, "rows": "none"},
        {"pdf_page": 4},
    ]
    kept, counts = deck_notes.items("ACME", END, pdf(CASE["pages"]), "c", "r", Model(odd))
    assert [i.page for i in kept] == [3]
    assert counts["rejected"] == {"bad_page": 1, "malformed": 2, "no_figures": 1}
    noise: dict[str, Any] = {"id": [0], "title": 4, "rows": {}}
    twice = Model([FIRST[1]], [noise, *SECOND])
    assert len(deck_notes.items("ACME", END, pdf(CASE["pages"]), "c", "r", twice)[0]) == 1


def _saved(prompts: list[str]) -> loop.Writer:
    def writer(prompt: str, ticker: str) -> str:
        prompts.append(prompt)
        return "[]" if "forward-looking numeric guidance" in prompt else "A good quarter."

    return writer


def test_a_report_with_one_figure_left_after_a_revision_gets_a_second(store: KernelStore) -> None:
    quarter(store)
    bodies = ["Margin was 30%. Churn was 9%.", "Margin was 30%.", "A good quarter."]
    asked: list[str] = []

    def writer(prompt: str, ticker: str) -> str:
        asked.append(prompt)
        return bodies[len(asked) - 1]

    done = loop.write_readout(store, "ACME", END, writer, model="fake")
    assert (done.status, done.revisions, len(asked)) == ("saved", 2, 3)
    assert "9%" in asked[1] and "<first_body>\nMargin was 30%." in asked[2]
    assert [f["figure"] for f in done.first_draft] == ["30%", "9%"]
    store.close()


def test_notes_never_rewrite_a_report_or_retry_a_refused_one(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    quarter(store)
    prompts: list[str] = []
    writer = _saved(prompts)
    first = loop.write_readout(store, "ACME", END, writer, model="fake")
    assert first.status == "saved" and len(prompts) == 1 and "deck_notes" not in prompts[0]
    deck = reader(store, Model(FIRST, SECOND))
    deck.read("ACME", END)
    assert deck.said[0]["admitted"] == 2
    never = reader(store, Model())
    for version in ("kernel-loop-readout@10", "kernel-loop-readout@later"):
        monkeypatch.setattr(loop, "PROMPT_VERSION", version)
        again = loop.write_readout(store, "ACME", END, writer, model="fake", read_deck=never.read)
        assert (again.status, again.artifact_id) == ("reused", first.artifact_id)
    assert len(prompts) == 1

    def refuse(prompt: str, ticker: str) -> str:
        prompts.append(prompt)
        return "Margin was 30%."

    quarter(store, "BETA")
    assert loop.write_readout(store, "BETA", END, refuse, model="fake").status == "refused"
    spent = len(prompts)
    reader(store, Model(FIRST, SECOND)).read("BETA", END)
    assert (
        loop.write_readout(store, "BETA", END, refuse, model="fake").status == "refused_unchanged"
    )
    assert len(prompts) == spent
    store.close()


def test_the_loop_reads_a_deck_before_its_report_and_backlog_decks_after_every_report(
    store: KernelStore, tmp_path: Path
) -> None:
    quarter(store)
    prompts: list[str] = []
    writer = _saved(prompts)
    assert loop.write_readout(store, "ACME", END, writer, model="fake").status == "saved"
    store.begin()
    store.set_portfolio(["ACME", "BETA"])
    store.commit()
    quarter(store, "BETA")
    order: list[str] = []
    model = Model(FIRST, SECOND, FIRST, SECOND)

    def read(prompt: str, ticker: str, documents: Sequence[bytes]) -> str:
        order.append(f"deck {ticker}")
        return model(prompt, ticker, documents)

    def write(prompt: str, ticker: str) -> str:
        order.append(f"report {ticker}")
        return writer(prompt, ticker)

    done = loop.run_once(
        store, tmp_path / "k.db", since="2026-09-30", writer=write, model="fake",
        deck_writer=read, now=lambda: NOON, sec=False, root=tmp_path,
        only=["ACME", "BETA"],  # the reported name first; a full pass takes missing readouts first
    )  # fmt: skip
    assert [r["status"] for r in done["readouts"]] == ["reused", "saved"]
    assert [(s["ticker"], s["status"]) for s in done["deck_notes"]] == [
        ("BETA", "read"),
        ("ACME", "read"),
    ]
    named = [o for o in order if o.startswith("deck") or o == "report BETA"]
    assert named[:3] == ["deck BETA", "deck BETA", "report BETA"] and named[-1] == "deck ACME"
    (asked,) = [p for p in prompts if '"deck_notes"' in p]
    assert TARGET in asked and "cite the note's own" in asked
    versions = [
        r["prompt_version"]
        for r in store.conn.execute("SELECT prompt_version FROM artifacts ORDER BY id")
        if str(r["prompt_version"]).startswith("kernel-loop-readout")
    ]
    assert versions == [loop.PROMPT_VERSION, loop.DECK_PROMPT_VERSION]
    store.close()
