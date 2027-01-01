"""Regression tests for post-preview terminal diagnostics."""

from contextlib import closing
from pathlib import Path

import pytest

from kernel import dcf, dcf_diagnostics
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests import dcf_synthetic as synthetic


@pytest.mark.parametrize("legacy", [False, True])
def test_diagnostics_use_stored_exit_pe_without_rederiving_it(tmp_path: Path, legacy: bool) -> None:
    inputs = {
        **synthetic.ACV,
        **{f"{case}:exit_multiple_y5": 14.0 for case in ("bear", "base", "bull")},
    }
    with closing(kit.store_for(tmp_path, "NOW")) as store:
        row = kit.saved(store, "NOW", "driver:acv", inputs)
        preview = dcf.detail_of(row)
        exits = preview["outputs"]["exit"]
        expected = {
            case: {h: round(e["implied_exit_pe"], 2) for h, e in entries.items()}
            for case, entries in exits.items()
        }
        for entries in exits.values():
            for e in entries.values():
                e["exit_equity_m"] *= 10
                if legacy:
                    e.pop("implied_exit_pe")
                    e.pop("implied_exit_pe_basis")
        diag, _ = dcf_diagnostics.compute(
            store, "NOW", "driver:acv", row, preview["inputs"], preview, None, kit.ON
        )
    assert set(expected) == {"bear", "base", "bull"}
    for case, entries in expected.items():
        assert set(entries) == {"5", "10"}
        for horizon, value in entries.items():
            got = diag["exit_by_case"][case][horizon]
            assert got.get("implied_exit_pe") == (None if legacy else value)
            assert got.get("implied_exit_pe_basis") == (
                None if legacy else "paid_out_gaap_post_sbc"
            )
