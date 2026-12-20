"""Kernel test options: the slow workbook recalculation tests run only when selected.

``serve_http`` is the one loopback test server the reader and roster tests share.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Leave out ``recalc`` tests unless ``-m`` names them (CI does) or ``KERNEL_RECALC=1``."""
    if "recalc" in str(config.option.markexpr or "") or os.environ.get("KERNEL_RECALC") == "1":
        return
    slow = [item for item in items if item.get_closest_marker("recalc")]
    if slow:
        config.hook.pytest_deselected(items=slow)
        items[:] = [item for item in items if not item.get_closest_marker("recalc")]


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
