"""Kernel test options: the slow workbook recalculation tests run only when selected."""

from __future__ import annotations

import os

import pytest


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Leave out ``recalc`` tests unless ``-m`` names them (CI does) or ``KERNEL_RECALC=1``."""
    if "recalc" in str(config.option.markexpr or "") or os.environ.get("KERNEL_RECALC") == "1":
        return
    slow = [item for item in items if item.get_closest_marker("recalc")]
    if slow:
        config.hook.pytest_deselected(items=slow)
        items[:] = [item for item in items if not item.get_closest_marker("recalc")]
