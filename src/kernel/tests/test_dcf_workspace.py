"""Tests for the browser DCF workspace: historical+forecast grid, KPI strip, quotes, and 409 save guard."""

from __future__ import annotations

import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from kernel import dcf, reader
from kernel.store import KernelStore
from kernel.tests.test_dcf_model_history import seed_meli_store


def _post(url: str, data: dict[str, str], origin: str) -> tuple[int, str]:
    body = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": origin,
        },
        method="POST",
    )

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args: Any, **kwargs: Any) -> Any:
            return None

    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(req, timeout=10) as resp:
            return int(resp.status), resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        return int(err.code), err.read().decode("utf-8")


def test_browser_dcf_workspace_renders_kpis_historicals_quotes_and_enforces_409(
    tmp_path: Path,
) -> None:
    store, row = seed_meli_store(tmp_path, q_count=3, add_break=False)
    # Add a verbatim speaker-labeled earnings call passage for the side panel
    doc_id = store.insert_one(
        "documents",
        {
            "issuer_id": 1,
            "kind": "ir_transcript",
            "period_end": "2026-09-30",
            "source": "ir",
        },
    )
    store.insert_one(
        "passages",
        {
            "document_id": doc_id,
            "kind": "prepared_remarks",
            "speaker": "Martin de los Santos",
            "locator_json": "{}",
            "text": "Our revenue growth and operating income margin reflect disciplined investment in logistics and credit.",
        },
    )
    store.commit()

    panel = reader.dcf_panel(store, "MELI")
    assert "dcf-kpi-strip" in panel
    assert "Year-5 Exit IRR" in panel and "Year-10 Exit IRR" in panel
    assert "FY24A" in panel and "FY25A" in panel and "LTM" in panel and "Imp. Q4" in panel
    assert "Martin de los Santos" in panel
    assert "disciplined investment in logistics and credit" in panel
    assert f"name='expected_run_id' value='{int(row['id'])}'" in panel
    db_path = store.path
    first_id = int(row["id"])
    store.close()

    # Spin up loopback HTTP server to verify Python preview, save, and stale-tab 409 Conflict
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    handler = reader.make_handler(db_path, tmp_path, "2026-01-01", port)
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    origin = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # 1. Python preview recalculates without saving a new row
        code, html = _post(
            f"{origin}/dcf/MELI",
            {
                "expected_run_id": str(first_id),
                "in:base:exit_multiple_y5": "14.5",
                "action": "preview",
            },
            origin,
        )
        assert code == 200 and "Preview" in html
        check_store = KernelStore.open(db_path)
        latest = dcf.latest(check_store, "MELI")
        assert latest is not None and int(latest["id"]) == first_id
        check_store.close()

        # 2. Save with fresh expected_run_id succeeds (303 See Other)
        code, _ = _post(
            f"{origin}/dcf/MELI",
            {
                "expected_run_id": str(first_id),
                "in:base:exit_multiple_y5": "14.5",
                "reason": "Raise Y5 multiple",
                "action": "save",
            },
            origin,
        )
        assert code == 303
        check_store = KernelStore.open(db_path)
        latest2 = dcf.latest(check_store, "MELI")
        assert latest2 is not None and int(latest2["id"]) != first_id
        second_id = int(latest2["id"])
        check_store.close()

        # 3. Stale-tab save reusing first_id MUST fail with 409 Conflict and NOT overwrite second_id
        code, body = _post(
            f"{origin}/dcf/MELI",
            {
                "expected_run_id": str(first_id),
                "in:base:exit_multiple_y5": "9.0",
                "reason": "Stale edit",
                "action": "save",
            },
            origin,
        )
        assert code == 409 and "Stale tab" in body
        check_store = KernelStore.open(db_path)
        latest3 = dcf.latest(check_store, "MELI")
        assert latest3 is not None and int(latest3["id"]) == second_id
        check_store.close()

        # 4. Save that violates M1 (bear > bull) MUST be blocked (400) by unified dcf_check gate
        code, body = _post(
            f"{origin}/dcf/MELI",
            {
                "expected_run_id": str(second_id),
                "in:bear:exit_multiple": "45.0",
                "in:bull:exit_multiple": "5.0",
                "reason": "Broken case order",
                "action": "save",
            },
            origin,
        )
        assert code == 400 and "blocked by DCF gate" in body
        check_store = KernelStore.open(db_path)
        latest4 = dcf.latest(check_store, "MELI")
        assert latest4 is not None and int(latest4["id"]) == second_id
        check_store.close()
    finally:
        server.shutdown()
        server.server_close()


def test_workspace_uses_issuer_currency_in_kpi_strip_and_renders_all_rationale_keys(
    tmp_path: Path,
) -> None:
    import json
    import sqlite3
    from typing import cast

    from kernel import dcf_workspace

    store, row = seed_meli_store(tmp_path, q_count=2, add_break=False)
    detail = json.loads(row["detail_json"])
    detail["source"]["assumption_pass"] = {
        "why": {
            "gross_margin": {
                "anchor": "Gross margin stabilized on logistics scale.",
                "counter_argument": "Free shipping subsidies could compress margin.",
                "observable": "Quarterly gross profit disclosure in 10-Q.",
            }
        }
    }
    chf_row = cast(sqlite3.Row, {**dict(row), "currency": "CHF"})
    html = dcf_workspace.workspace_html(store, "MELI", chf_row, detail)
    # KPI strip uses issuer quote currency (CHF ), never hardcoded $
    kpi_section = html.split("<div class='dcf-ws'")[0]
    assert "CHF " in kpi_section and "$" not in kpi_section
    # Side panel renders anchor, counter_argument, and observable
    assert "Gross margin stabilized on logistics scale." in html
    assert "Free shipping subsidies could compress margin." in html
    assert "Quarterly gross profit disclosure in 10-Q." in html
    store.close()
