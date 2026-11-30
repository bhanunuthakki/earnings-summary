"""``src/kernel/requirements.txt`` names exactly the third-party packages the kernel imports."""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

KERNEL = Path(__file__).resolve().parents[1]
FIRST_PARTY = {"kernel", "ui"}  # ui: the shared design tokens in the same checkout
PACKAGE = {  # import name -> distribution
    "googleapiclient": "google-api-python-client",
    "google": "google-auth",
    "google_auth_oauthlib": "google-auth-oauthlib",
}


def imported() -> set[str]:
    """Third-party roots imported by the kernel and by the ``ui`` modules it reaches."""
    found: set[str] = set()
    queue = [p for p in KERNEL.rglob("*.py") if "tests" not in p.relative_to(KERNEL).parts]
    seen: set[Path] = set()
    while queue:
        path = queue.pop()
        if path in seen:
            continue
        seen.add(path)
        tree = ast.parse(path.read_text("utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                found.add(node.module.split(".")[0])
                if node.module.startswith("ui."):
                    queue.append(KERNEL.parent / "ui" / f"{node.module.split('.')[1]}.py")
            elif (  # importlib.import_module("google.oauth2.credentials") and the like
                isinstance(node, ast.Call)
                and getattr(node.func, "attr", None) == "import_module"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                found.add(node.args[0].value.split(".")[0])
    # ui.controls imports legacy src modules inside functions the reader never calls; they are
    # first-party code in this checkout, not packages to install.
    local = {p.stem for p in KERNEL.parent.iterdir() if p.is_dir() or p.suffix == ".py"}
    return {
        PACKAGE.get(name, name)
        for name in found - FIRST_PARTY - local
        if name not in sys.stdlib_module_names and name != "__future__"
    }


def test_requirements_list_every_kernel_import_and_nothing_else() -> None:
    lines = (KERNEL / "requirements.txt").read_text("utf-8").splitlines()
    listed = {re.split(r"[=<>!~]", line, maxsplit=1)[0].strip() for line in lines}
    listed = {name for name in listed if name and not name.startswith("#")}
    assert listed == imported()
