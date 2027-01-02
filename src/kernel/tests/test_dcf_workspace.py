"""Tests for the browser DCF workspace: historical+forecast grid, KPI strip, quotes, and 409 save guard."""

from __future__ import annotations

import json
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
from kernel.tests.dcf_synthetic import FCFF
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


def test_workspace_engine_parity_across_platform_fcfe_and_fcff(tmp_path: Path) -> None:
    """Shift-left parity gate: platform_fcfe (e.g. NU) and fcff (e.g. NVO/LLY/SPCX) must render
    historical columns, engine-appropriate rows, discount rate, paid-out Exit IRR, accurate grade
    badge, clean drawer title (no Google Sheets sync), and Tier A standing for specialized models."""
    import datetime as dt
    import json

    from kernel import dcf_judge, dcf_tier, reader_v4
    from kernel.tests.dcf_synthetic import PLATFORM

    store = KernelStore.create(tmp_path / "parity.db")
    try:
        store.ensure_metrics(
            [
                {"key": k, "family": "financial", "label": k}
                for k in (
                    "fin:revenue",
                    "fin:gross_profit",
                    "fin:net_income",
                    "fin:operating_income",
                )
            ]
        )
        # --- 1. Seed NU (Portfolio, platform_fcfe) with FY22-FY24 historicals + graded not_cleared ---
        nu_id = store.ensure_issuer("NU", list_type="portfolio")
        doc_id = store.insert_one(
            "documents",
            {"issuer_id": nu_id, "kind": "20-F", "period_end": "2024-12-31", "source": "sec"},
        )
        for fy, rev, gp, ni in (
            ("2022-12-31", 4.79e9, 1.68e9, 0.20e9),
            ("2023-12-31", 8.03e9, 3.49e9, 1.03e9),
            ("2024-12-31", 11.52e9, 5.25e9, 1.97e9),
        ):
            for metric, val in (
                ("fin:revenue", rev),
                ("fin:gross_profit", gp),
                ("fin:net_income", ni),
            ):
                store.insert_one(
                    "facts",
                    {
                        "issuer_id": nu_id,
                        "document_id": doc_id,
                        "metric_key": metric,
                        "period_end": fy,
                        "period_type": "FY",
                        "value": val,
                        "unit": "USD",
                        "currency": "USD",
                        "kind": "reported",
                        "status": "admitted",
                    },
                )
        store.commit()

        nu_inputs: dict[str, Any] = {**PLATFORM, "forecast_start_year": 2027}
        nu_row = dcf.save(
            store,
            "NU",
            "platform_fcfe",
            nu_inputs,
            on="2026-12-30",
            source={"assumption_pass": {"model": "gemini-4-neon-high"}},
        )
        # Record a real run-native not_cleared grade with 1 verified P1 finding
        _, _, weights = dcf_judge.rubric()
        pkt = dcf_judge.packet_run(store, nu_row, on="2026-12-30", gate=False)
        reply = json.dumps(
            {
                "scores": {**dict.fromkeys(weights, 1.0), "peer_and_market_triangulation": 0.5},
                "questions": dict.fromkeys(dcf_judge.QUESTIONS, "Answered."),
                "findings": [
                    {
                        "cell": "run:inputs:exit_pe",
                        "quote": pkt.run_fields["run:inputs:exit_pe"],
                        "evidence": ["run:outputs:value_per_share"],
                        "severity": "P1",
                        "dimension": "peer_and_market_triangulation",
                        "defect": "Exit P/E lacks peer basis note.",
                        "effect": "Owner cannot verify peer multiple basis.",
                    }
                ],
            }
        )
        dcf_judge.grade_run(
            store,
            "NU",
            "claude-opus-5-6",
            lambda _p: reply,
            on="2026-12-30",
            gate=False,
        )

        # Tier A (not Tier A pending) because NU has a specialized platform_fcfe model
        assert dcf_tier.of(store, "NU").state == "tier_a"
        nu_summary = reader_v4.dcf_summary(store, nu_id, "NU")
        assert "Tier A pending" not in nu_summary

        nu_panel = reader.dcf_panel(store, "NU")
        assert "Google Sheets" not in nu_panel
        assert "Ungraded / not cleared" not in nu_panel
        assert "Not cleared (1 P1)" in nu_panel
        # Historical columns populated (FY23A & FY24A compact) and forecast starts FY27E
        assert "FY23A" in nu_panel and "FY24A" in nu_panel and "FY27E" in nu_panel
        # Cost of equity shown cleanly (never — / —)
        assert "Cost of equity" in nu_panel and "— / —" not in nu_panel
        # Paid-out Year-5 & Year-10 Exit IRR populated on P/E basis
        assert "Year-5 Exit IRR" in nu_panel and "Not configured" not in nu_panel
        assert "x P/E" in nu_panel and "x MOIC" in nu_panel
        # Bank/fintech driver rows and yellow editable levers rendered
        for expected in (
            "Customers (M)",
            "Monthly ARPAC",
            "Credit portfolio",
            "Net revenue",
            "Gross profit",
            "Net income",
            "Net margin %",
            "Free cash flow to equity (FCFE)",
            "Customer Growth (Near)",
            "Exit P/E Multiple (x)",
        ):
            assert expected in nu_panel, f"missing {expected!r} in NU platform_fcfe workspace"
        # Simulate pre-PR saved run lacking outputs["exit"] -> workspace still computes Exit IRR on the fly
        nu_detail = json.loads(nu_row["detail_json"])
        nu_detail["outputs"].pop("exit", None)
        from kernel import dcf_workspace

        nu_legacy_html = dcf_workspace.workspace_html(store, "NU", nu_row, nu_detail)
        assert "Not configured" not in nu_legacy_html and "x P/E" in nu_legacy_html

        # --- 2. Seed NVO (Evaluation, fcff) with FY24-FY25 historicals ---
        store.add_to_list("evaluation", "NVO", added_at="2026-11-01T00:00:00+00:00")
        nvo_id = store.ensure_issuer("NVO")
        nvo_doc = store.insert_one(
            "documents",
            {"issuer_id": nvo_id, "kind": "20-F", "period_end": "2025-12-31", "source": "sec"},
        )
        for fy, rev, ebit in (("2024-12-31", 290e9, 128e9), ("2025-12-31", 309e9, 127.7e9)):
            for metric, val in (("fin:revenue", rev), ("fin:operating_income", ebit)):
                store.insert_one(
                    "facts",
                    {
                        "issuer_id": nvo_id,
                        "document_id": nvo_doc,
                        "metric_key": metric,
                        "period_end": fy,
                        "period_type": "FY",
                        "value": val,
                        "unit": "DKK",
                        "currency": "DKK",
                        "kind": "reported",
                        "status": "admitted",
                    },
                )
        store.commit()
        fcff_inputs: dict[str, Any] = {
            **FCFF,
            "valuation_date": dt.date(2026, 12, 30).toordinal(),
            "fiscal_year_end": dt.date(2026, 12, 31).toordinal(),
        }
        nvo_row = dcf.save(store, "NVO", "fcff", fcff_inputs, on="2026-12-30", source={})
        nvo_panel = reader.dcf_panel(store, "NVO")
        assert "Ungraded / not cleared" not in nvo_panel
        assert ">Ungraded<" in nvo_panel  # genuinely ungraded
        assert "FY24A" in nvo_panel and "FY25A" in nvo_panel and "FY26E" in nvo_panel
        assert "WACC" in nvo_panel and "— / —" not in nvo_panel
        assert "Not configured" not in nvo_panel and "x MOIC" in nvo_panel
        for expected in (
            "Net revenue",
            "Operating income (EBIT)",
            "Operating margin %",
            "Depreciation &amp; amortization",
            "Capital expenditure",
            "Owner free cash flow",
        ):
            assert expected in nvo_panel, f"missing {expected!r} in NVO fcff workspace"
        # Legacy fcff run lacking stored outputs["exit"] still computes Exit IRR on the fly
        nvo_detail = json.loads(nvo_row["detail_json"])
        nvo_detail["outputs"].pop("exit", None)
        nvo_legacy_html = dcf_workspace.workspace_html(store, "NVO", nvo_row, nvo_detail)
        assert "Not configured" not in nvo_legacy_html and "x MOIC" in nvo_legacy_html
        # Neither WACC nor Ke present -> single clean "—", never "— / —"
        nvo_detail["outputs"].pop("wacc", None)
        nvo_detail["outputs"].pop("cost_of_equity", None)
        no_rate_html = dcf_workspace.workspace_html(store, "NVO", nvo_row, nvo_detail)
        assert "— / —" not in no_rate_html and "Discount rate" in no_rate_html
    finally:
        store.close()


def test_an_fcff_workspace_shows_and_edits_the_year5_exit_multiple(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    lever = "name='in:exit_multiple_y5' value='{}' aria-label='exit_multiple_y5'"
    try:
        store.begin()
        store.add_to_list("evaluation", "NVO", added_at="2026-11-01T00:00:00+00:00")
        store.ensure_issuer("NVO")
        dcf.save(store, "NVO", "fcff", FCFF, on="2026-12-30", source={})
        store.commit()
        panel = reader.dcf_panel(store, "NVO")
        assert lever.format("") in panel  # blank until set: Year 5 uses the Year-10 multiple
        assert "Y5 Exit Multiple (x)" in panel and "Y10 Exit Multiple (x)" in panel
        assert panel.count("14.0x EBITDA") == 2

        dcf.edit(store, "NVO", {"exit_multiple_y5": "18"}, on="2026-12-30", preview=False)
        panel = reader.dcf_panel(store, "NVO")
        assert lever.format("18.0") in panel
        assert panel.count("18.0x EBITDA") == 1 and panel.count("14.0x EBITDA") == 1
        latest = dcf.latest(store, "NVO")
        assert latest is not None
        exits = json.loads(latest["detail_json"])["outputs"]["exit"]["base"]
        assert exits["5"]["irr"] != exits["10"]["irr"]
        assert all(f"{exits[h]['irr']:.1%}" in panel for h in ("5", "10"))

        changes = {"terminal_method": "Perpetuity", "exit_multiple_y5": ""}
        dcf.edit(store, "NVO", changes, on="2026-12-30", preview=False)
        assert "in:exit_multiple_y5" not in reader.dcf_panel(store, "NVO")
    finally:
        store.close()
