"""The kernel imports only itself, the standard library and ``src/kernel/requirements.txt``.

``requirements.txt`` names exactly the third-party packages the kernel (tests excluded)
imports; the tests may add pytest and the optional ``formulas``. Any other top-level import,
such as a legacy package elsewhere in ``src/``, fails here.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

KERNEL = Path(__file__).resolve().parents[1]
PACKAGE = {  # import name -> distribution
    "googleapiclient": "google-api-python-client",
    "google": "google-auth",
    "google_auth_oauthlib": "google-auth-oauthlib",
}
TEST_ONLY = {"pytest", "formulas"}  # formulas: `pytest -m recalc`, via importorskip


def imported(*, tests: bool) -> set[str]:
    """Distributions of the non-stdlib, non-kernel roots the kernel (or its tests) imports."""
    found: set[str] = set()
    for path in KERNEL.rglob("*.py"):
        if ("tests" in path.relative_to(KERNEL).parts) != tests:
            continue
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if isinstance(node, ast.Import):
                found |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                found.add(node.module.split(".")[0])
            elif (  # importlib.import_module("google.oauth2.credentials") and the like
                isinstance(node, ast.Call)
                and getattr(node.func, "attr", None) in {"import_module", "importorskip"}
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                found.add(node.args[0].value.split(".")[0])
    return {
        PACKAGE.get(name, name)
        for name in found - {"kernel", "__future__"}
        if name not in sys.stdlib_module_names
    }


def listed() -> set[str]:
    lines = (KERNEL / "requirements.txt").read_text("utf-8").splitlines()
    names = {re.split(r"[=<>!~]", line, maxsplit=1)[0].strip() for line in lines}
    return {name for name in names if name and not name.startswith("#")}


def test_requirements_list_every_kernel_import_and_nothing_else() -> None:
    assert listed() == imported(tests=False)


def test_kernel_tests_import_nothing_outside_the_kernel_and_its_requirements() -> None:
    assert imported(tests=True) <= listed() | TEST_ONLY
