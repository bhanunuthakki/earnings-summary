"""Offline unit tests for the read-only 13F & House PTR chat helper."""

from __future__ import annotations

import ast
import datetime as dt
import importlib.util
import io
import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

import pytest

SCRIPT_PATH = (
    Path(__file__).resolve().parents[1]
    / "skills"
    / "ownership-disclosure-scan"
    / "scripts"
    / "ownership_scan.py"
)


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("ownership_scan", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ownership_scan"] = mod
    spec.loader.exec_module(mod)
    return mod


scan = _load_module()


def test_watchlist_has_20_verified_unique_managers() -> None:
    investors = scan.load_watchlist()
    assert len(investors) == 20
    assert len({inv.key for inv in investors}) == 20
    assert len({inv.cik for inv in investors}) == 20
    for inv in investors:
        assert len(inv.cik) == 10 and inv.cik.isdigit()
        assert inv.person and inv.firm and inv.style
    keys = {inv.key for inv in investors}
    assert {"tepper", "altimeter", "druckenmiller"}.issubset(keys)


def test_resolve_managers_supports_key_name_and_custom_cik() -> None:
    wl = scan.load_watchlist()
    picked = scan.resolve_managers(wl, ["tepper", "Druckenmiller", "1541617"])
    assert [inv.key for inv in picked] == ["tepper", "druckenmiller", "altimeter"]
    custom = scan.resolve_managers(wl, ["999999"])
    assert custom[0].cik == "0000999999"


def test_thousands_unit_auto_detection_and_cover_reconciliation() -> None:
    # Duquesne-style XML where value is reported in $1,000s (AMZN at $250/sh -> 0.25 raw)
    info_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <informationTable xmlns="http://www.sec.gov/edgar/document/thirteenf/informationtable">
      <infoTable>
        <nameOfIssuer>AMAZON COM INC</nameOfIssuer>
        <cusip>023135106</cusip>
        <value>250000</value>
        <shrsOrPrnAmt><sshPrnamt>1000000</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt>
      </infoTable>
      <infoTable>
        <nameOfIssuer>NVIDIA CORP</nameOfIssuer>
        <cusip>67066G104</cusip>
        <value>140000</value>
        <shrsOrPrnAmt><sshPrnamt>1000000</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt>
      </infoTable>
    </informationTable>"""
    cover_xml = b"""<edgarSubmission>
      <periodOfReport>09-30-2026</periodOfReport>
      <tableEntryTotal>2</tableEntryTotal>
      <tableValueTotal>390004</tableValueTotal>
    </edgarSubmission>"""

    rows, count = scan.parse_info_table_xml(info_xml)
    cover = scan.parse_cover_xml(cover_xml)
    ref = scan.FilingRef("13F-HR", "0001-26-000001", "2026-11-16", "2026-09-30", "2026-11-16T16:00")
    eff, meta = scan.apply_amendments([(ref, cover, rows, count)])
    assert meta["value_unit"] == "thousands_scaled"
    assert meta["partial"] is False
    assert eff[scan.HoldingKey("023135106", "", "SH")].value_usd == 250_000_000
    assert eff[scan.HoldingKey("67066G104", "", "SH")].value_usd == 140_000_000


def test_amendments_and_option_separation_and_split_flagging() -> None:
    ref_orig = scan.FilingRef(
        "13F-HR", "0001-26-000001", "2026-08-14", "2026-06-30", "2026-08-14T16:00"
    )
    ref_add = scan.FilingRef(
        "13F-HR/A", "0001-26-000002", "2026-11-16", "2026-06-30", "2026-11-16T16:00"
    )
    cov_orig = scan.CoverMeta("06-30-2026", "", 2, 110_000_000, False, False)
    cov_add = scan.CoverMeta("06-30-2026", "NEW HOLDINGS", 1, 20_000_000, False, False)
    orig_rows = [
        scan.Position("G7997R103", "SEAGATE", "", "SH", 1_000_000, 100_000_000),
        scan.Position("G7997R103", "SEAGATE", "Call", "SH", 100_000, 10_000_000),
    ]
    add_rows = [scan.Position("023135106", "AMAZON", "", "SH", 100_000, 20_000_000)]

    prior, prior_meta = scan.apply_amendments(
        [(ref_orig, cov_orig, orig_rows, 2), (ref_add, cov_add, add_rows, 1)]
    )
    assert prior_meta["position_count"] == 3  # equity, call, and added holding all distinct

    # Current quarter: 2-for-1 split on AMAZON (200k shares, same ~$20M value), Call exited
    current = {
        scan.HoldingKey("G7997R103", "", "SH"): scan.Position(
            "G7997R103", "SEAGATE", "", "SH", 1_500_000, 160_000_000
        ),
        scan.HoldingKey("023135106", "", "SH"): scan.Position(
            "023135106", "AMAZON", "", "SH", 200_000, 20_500_000
        ),
    }
    moves = {(m["cusip"], m["kind"]): m["move"] for m in scan.diff_positions(prior, current)}
    assert moves[("G7997R103", "Equity")] == "add"
    assert moves[("G7997R103", "Call")] == "exit"
    assert moves[("023135106", "Equity")] == "ambiguous_split"


def test_openfigi_retries_letter_prefixed_cusips_as_cins() -> None:
    calls: list[list[dict[str, str]]] = []

    def fake_post(jobs: list[dict[str, str]]) -> list[dict[str, Any]]:
        calls.append(jobs)
        out: list[dict[str, Any]] = []
        for job in jobs:
            if job["idType"] == "ID_CUSIP" and job["idValue"] == "023135106":
                out.append({"data": [{"ticker": "AMZN"}]})
            elif job["idType"] == "ID_CINS" and job["idValue"] == "G7997R103":
                out.append({"data": [{"ticker": "STX"}]})
            else:
                out.append({"warning": "No identifier found."})
        return out

    mapped = scan.map_cusips_to_tickers(["023135106", "G7997R103"], poster=fake_post)
    assert mapped == {"023135106": "AMZN", "G7997R103": "STX"}
    assert len(calls) == 2 and calls[1][0]["idType"] == "ID_CINS"


def test_house_ptr_strips_nul_bytes_flags_scans_and_marks_senate_unchecked() -> None:
    xml_2026 = b"""<FinancialDisclosure>
      <Member>
        <Last>Evans</Last><First>Dwight</First><FilingType>P</FilingType>
        <StateDst>PA03</StateDst><Year>2026</Year><FilingDate>12/23/2026</FilingDate>
        <DocID>20038106</DocID>
      </Member>
      <Member>
        <Last>Rogers</Last><First>Harold</First><FilingType>P</FilingType>
        <StateDst>KY05</StateDst><Year>2026</Year><FilingDate>12/20/2026</FilingDate>
        <DocID>8221310</DocID>
      </Member>
    </FinancialDisclosure>"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("2026FD.xml", xml_2026)
    zip_bytes = buf.getvalue()

    def fake_fetch(url: str, headers: dict[str, str]) -> bytes:
        if url.endswith("2026FD.zip"):
            return zip_bytes
        if "20038106.pdf" in url:
            return b"DIGITAL_PDF"
        if "8221310.pdf" in url:
            return b"SCANNED_PDF"
        raise AssertionError(f"unexpected URL {url}")

    def fake_pdf(data: bytes) -> str:
        if data == b"DIGITAL_PDF":
            return (
                "F\x00\x00 S\x00\x00: New\n"
                "SP NVIDIA Corporation - Common Stock (NVDA) [ST] S 12/11/2026 12/12/2026 $1,001 - $15,000\n"
            )
        return "   "  # scanned image PDF -> 0 useful chars

    report = scan.scan_house_ptrs(
        days=30,
        today=dt.date(2026, 12, 25),
        fetch=fake_fetch,
        pdf_extractor=fake_pdf,
    )
    assert report["senate_status"] == "not_checked_backend_blocked"
    assert report["house_receipt"]["coverage"] == "partial"
    assert report["house_receipt"]["scanned_not_read_count"] == 1
    assert len(report["trades"]) == 1
    trade = report["trades"][0]
    assert (trade["ticker"], trade["owner"], trade["tx_type"], trade["amount_band"]) == (
        "NVDA",
        "SP",
        "S",
        "$1,001 - $15,000",
    )


def _result(key: str, style: str, **moves: list[str]) -> dict[str, Any]:
    """One manager's scan: ``new=["NVDA"]``; a ``:Put`` suffix makes the row an option."""
    rows = {
        bucket: [
            {"ticker": t.partition(":")[0], "cusip": "", "kind": t.partition(":")[2] or "Equity"}
            for t in tickers
        ]
        for bucket, tickers in moves.items()
    }
    investor = {"key": key, "person": key.title(), "firm": f"{key} LP", "cik": key, "style": style}
    return {"investor": investor, "moves": rows}


def test_consensus_and_divergences_are_separate_and_carry_each_mandate() -> None:
    results = [
        _result("macro", "macro/tech", trim=["NVDA"], new=["AMZN"], exit=["META"]),
        _result("growth", "growth/tech", add=["NVDA", "AMZN"], trim=["META"]),
        _result("quality", "quality/growth", new=["NVDA"], add=["MSFT"]),
        {"investor": {"person": "Down"}, "coverage": "failed", "reason": "timeout"},
    ]
    consensus, divergences = scan._cross_fund_positioning(results)

    def who(key: str, style: str, move: str) -> dict[str, str]:
        return {"person": key.title(), "firm": f"{key} LP", "style": style, "move": move}

    assert consensus == [
        {
            "ticker": "AMZN",
            "direction": "buying",
            "managers": [who("macro", "macro/tech", "new"), who("growth", "growth/tech", "add")],
        },
        {
            "ticker": "META",
            "direction": "selling",
            "managers": [who("macro", "macro/tech", "exit"), who("growth", "growth/tech", "trim")],
        },
    ]  # one mover (MSFT) is neither
    assert divergences == [
        {
            "ticker": "NVDA",
            "buyers": [
                who("growth", "growth/tech", "add"),
                who("quality", "quality/growth", "new"),
            ],
            "sellers": [who("macro", "macro/tech", "trim")],
        }
    ]


def test_options_and_one_manager_on_both_sides_make_no_divergence() -> None:
    results = [
        _result("macro", "macro/tech", new=["NVDA:Put", "FOO"], exit=["FOO"]),
        _result("growth", "growth/tech", trim=["NVDA"], add=["FOO"]),
    ]
    assert scan._cross_fund_positioning(results) == ([], [])


def test_13f_output_emits_both_lists(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    moves: dict[str, dict[str, list[str]]] = {
        "tepper": {"trim": ["NVDA"], "add": ["AMZN"]},
        "altimeter": {"add": ["NVDA", "AMZN"]},
    }

    def fake_scan(inv: Any, **_kwargs: object) -> dict[str, Any]:
        return _result(inv.key, inv.style, **moves[inv.key])

    monkeypatch.setenv("EDGAR_USER_AGENT", "test")
    monkeypatch.setattr(scan, "scan_manager_13f", fake_scan)
    assert scan.main(["13f", "--manager", "tepper", "--manager", "altimeter"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [(row["ticker"], row["direction"]) for row in out["consensus"]] == [("AMZN", "buying")]
    (split,) = out["divergences"]
    assert split["ticker"] == "NVDA"
    assert (split["buyers"][0]["style"], split["sellers"][0]["style"]) == (
        "growth/tech",
        "macro/tech",
    )


@pytest.mark.parametrize(
    "payload",
    [
        b'<!DOCTYPE z [<!ENTITY a "a"><!ENTITY b "&a;&a;">]><z>&b;</z>',
        b'<!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]><x>&e;</x>',
        b'<!DOCTYPE x [<!ENTITY % p SYSTEM "http://127.0.0.1:1/p"> %p;]><x/>',
        b'<!DOCTYPE x [<!NOTATION n SYSTEM "cmd"><!ENTITY u SYSTEM "f" NDATA n>]><x/>',
        b"not xml",
        b"",
    ],
)
def test_every_parser_rejects_entities_and_bad_xml(payload: bytes) -> None:
    for parse in (scan.parse_cover_xml, scan.parse_info_table_xml):
        with pytest.raises(ET.ParseError):
            parse(payload)
    with pytest.raises(ET.ParseError):
        scan.parse_house_index_xml(payload, since=dt.date(2026, 1, 1))


def test_script_needs_no_xml_package_and_runs_standalone() -> None:
    roots: set[str] = set()
    for node in ast.walk(ast.parse(SCRIPT_PATH.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            roots |= {alias.name.partition(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            roots.add(str(node.module).partition(".")[0])
    assert roots - sys.stdlib_module_names == {"requests", "pypdf", "kernel"}
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    done = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "watchlist"],
        env=env, capture_output=True, text=True, check=True,
    )  # fmt: skip
    assert len(json.loads(done.stdout)) == 20
