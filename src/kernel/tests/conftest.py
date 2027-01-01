"""Kernel test options: the slow workbook recalculation tests run only when selected.

``serve_http`` is the one loopback test server the reader and roster tests share.
``semiannual_issuer`` configures a synthetic foreign issuer for one test.
"""

from __future__ import annotations

import datetime as dt
import os
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from kernel import issuers, loop, roster
from kernel.store import KernelStore

os.environ.pop("DCF_GSHEETS_FOLDER", None)  # the owner's Drive folder never reaches a test


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Leave out ``recalc`` tests unless ``-m`` names them (CI does) or ``KERNEL_RECALC=1``."""
    if "recalc" in str(config.option.markexpr or "") or os.environ.get("KERNEL_RECALC") == "1":
        return
    slow = [item for item in items if item.get_closest_marker("recalc")]
    if slow:
        config.hook.pytest_deselected(items=slow)
        items[:] = [item for item in items if not item.get_closest_marker("recalc")]


@pytest.fixture(autouse=True)
def _noon_pt_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests clock-deterministic outside the PT protected windows (03:55-05:05 PT,
    day-1 19:55-23:35 PT). Tests exercising protected windows pass ``now`` or override ``_clock``."""
    noon_pt = dt.datetime(2026, 11, 2, 12, 0, tzinfo=loop.PT)
    monkeypatch.setattr(loop, "_clock", lambda: noon_pt)


@pytest.fixture(autouse=True)
def _no_local_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test reaches a model that happens to run on this machine: nothing listens on port 9."""
    monkeypatch.setenv("ES_OLLAMA_URL", "http://127.0.0.1:9")


_real_group = roster.group


@pytest.fixture(autouse=True)
def _every_company_is_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test's issuer counts as held unless the test lists it or asks for ``company_rules``."""

    def group(store: KernelStore, ticker: str) -> str | None:
        return _real_group(store, ticker) or "Portfolio"

    monkeypatch.setattr(roster, "group", group)


@pytest.fixture
def company_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    """The lists decide, as in production."""
    monkeypatch.setattr(roster, "group", _real_group)


@pytest.fixture
def semiannual_issuer(monkeypatch: pytest.MonkeyPatch) -> str:
    """The ticker of a synthetic HKEX issuer: USD reports twice a year, none of them at SEC."""
    ticker = "9999.HK"
    held = {
        **issuers._all(),  # pyright: ignore[reportPrivateUsage]
        ticker: {
            "currency": "USD",
            "fiscal_year_end": "1231",
            "cadence": "semiannual",
            "sec_filer": False,
        },
    }
    monkeypatch.setattr(issuers, "_all", lambda: held)  # the cached original is left untouched
    return ticker


@contextmanager
def serve_http(
    handler: type[BaseHTTPRequestHandler] | Callable[[int], type[BaseHTTPRequestHandler]],
) -> Generator[str]:
    """Serve ``handler`` on a free loopback port and yield its base URL.

    ``handler`` is a request handler class or a factory that takes the bound port. The
    short poll interval lets ``shutdown`` return in milliseconds instead of half a second.
    """
    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = server.server_address[1]
    server.RequestHandlerClass = handler if isinstance(handler, type) else handler(port)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.005}, daemon=True
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
