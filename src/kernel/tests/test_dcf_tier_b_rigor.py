"""Tests for Tier-B FCFF engine drift invariants (workbook-only tests removed)."""

from __future__ import annotations

from pathlib import Path

from kernel import dcf
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests import dcf_synthetic as synthetic

DAY = "2026-12-26"


def test_fcff_legacy_inputs_have_zero_engine_drift(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "ACME")
    row = kit.saved(store, "ACME", "fcff", dict(synthetic.FCFF), on=DAY)
    assert dcf.engine_drift(row) is None
