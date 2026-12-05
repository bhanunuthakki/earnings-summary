"""Open questions for the owner (``kernel.review`` and ``/review``): an agent adds one, the owner
answers on the page or the CLI, and the answer is recorded; a pre-K9 row keeps working."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from kernel import __main__ as cli
from kernel import reader, review
from kernel.store import KernelStore


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    yield kernel
    kernel.close()


def test_add_list_answer_records_the_answer(store: KernelStore) -> None:
    key = review.add(store, "Keep the old factor?", "A review flagged it.", ref="q-1")
    assert key == "review:questions:q-1"
    assert review.add(store, "Keep the old factor?", "Again.", ref="q-1") == key
    [open_q] = review.questions(store)
    assert (open_q["answer"], open_q["summary"]) == (None, "A review flagged it.")
    done = review.answer(store, key, "Keep it until Q4.")
    assert done["answer"] == "Keep it until Q4." and done["answered_at"]
    assert review.questions(store)[0]["answer"] == "Keep it until Q4."
    with pytest.raises(ValueError, match="no question"):
        review.answer(store, "review:questions:nope", "x")
    with pytest.raises(ValueError, match="needs text"):
        review.answer(store, key, " ")
    with pytest.raises(ValueError, match="link"):
        review.add(store, "Bad link?", link="javascript:alert(1)")


@pytest.mark.parametrize(
    "link",
    ["javascript:alert(1)", "//evil.example/x", "/\\evil.example", "/\t/evil.example", "data:x"],
)
def test_a_stored_link_the_reader_cannot_vouch_for_is_shown_as_text(
    store: KernelStore, link: str
) -> None:
    row = {"category": "questions", "ref": "bad", "title": "Open <this>?", "link": link}
    store.begin()
    store.put_setting("review:questions:bad", json.dumps(row | {"mark": None}))
    store.commit()
    page = reader.review_page(store)
    assert "Open &lt;this&gt;?" in page and "evil.example" not in page
    assert "javascript:" not in page and "href='data:" not in page


def test_a_pre_k9_question_row_still_reads(store: KernelStore) -> None:
    old = {"category": "questions", "ref": "old", "title": "Drop it?", "date": "2026-11-20"}
    store.begin()
    store.put_setting("review:questions:old", json.dumps(old | {"mark": "discard"}))
    store.put_setting("review:questions:open", json.dumps(old | {"ref": "open", "mark": None}))
    store.put_setting("review:evaluation:x", json.dumps({"category": "evaluation"}))
    store.commit()
    found = review.questions(store)
    assert [(q["key"], q["answer"]) for q in found] == [
        ("review:questions:open", None),
        ("review:questions:old", "discard"),
    ]


def test_cli_add_list_answer(store: KernelStore, capsys: pytest.CaptureFixture[str]) -> None:
    db = str(store.path)
    store.close()

    def run(*words: str) -> object:
        capsys.readouterr()
        assert cli.main(["review", words[0], "--db", db, *words[1:]]) == 0
        return json.loads(capsys.readouterr().out)

    key = "review:questions:drop-the-old-lens"
    assert run("add", "--title", "Drop the old lens?") == {"key": key}
    listed = run("list")
    assert isinstance(listed, dict) and listed["open"] == 1
    answered = run("answer", "--key", key, "--text", "Yes, drop it.")
    assert isinstance(answered, dict) and answered["answer"] == "Yes, drop it."
    assert run("list") == {"open": 0, "questions": [answered | {"key": key}]}
    assert cli.main(["review", "add", "--db", db]) == 4  # a question needs a title


@pytest.fixture
def base(store: KernelStore, tmp_path: Path) -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = server.server_address[1]
    server.RequestHandlerClass = reader.make_handler(store.path, tmp_path, "2026-09-30", port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}"
    server.shutdown()
    server.server_close()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def _post(url: str, data: dict[str, str], origin: str) -> int:
    request = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode())
    request.add_header("Origin", origin)
    try:
        with urllib.request.build_opener(_NoRedirect).open(request) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def _get(url: str) -> str:
    with urllib.request.urlopen(url) as response:
        return response.read().decode()


def test_page_lists_open_questions_and_the_form_records_an_answer(
    base: str, store: KernelStore
) -> None:
    assert "No question is waiting." in _get(base + "/review")
    key = review.add(store, "Keep the <old> lens?", "Two reviews disagree.", link="/c/ACME")
    page = _get(base + "/review")
    assert "1 open" in page and "Keep the &lt;old&gt; lens?" in page and "href='/c/ACME'" in page
    assert f"name='key' value='{key}'" in page
    assert "Open questions for you: 1" in _get(base + "/")
    assert _post(base + "/review", {"key": key, "answer": "Keep"}, "https://evil.example") == 403
    assert _post(base + "/review", {"key": key, "answer": ""}, base) == 400
    assert _post(base + "/review", {"key": key, "answer": "Keep it."}, base) == 303
    assert review.questions(store)[0]["answer"] == "Keep it."
    page = _get(base + "/review")
    assert "0 open" in page and "answered</span> Keep it." in page and "name='answer'" not in page
