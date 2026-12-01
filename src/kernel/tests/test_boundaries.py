"""Architectural boundaries for ``src/kernel``: sole SQL owner, legacy isolation, zero type-ignores."""

from __future__ import annotations

import ast
import io
import re
import tokenize
from pathlib import Path

KERNEL = Path(__file__).resolve().parents[1]
SRC = KERNEL.parent
EXECUTION = SRC.parent / "execution"

# ``store.py`` is the sole SQL writer/reader of the kernel DB; ``legacy.py`` and
# ``host_remote.py`` open read-only connections guarded by ``PRAGMA query_only``.
READ_ONLY_SQL_MODULES = frozenset({"host_remote.py", "legacy.py"})
SQL_OWNERS = frozenset({"store.py"}) | READ_ONLY_SQL_MODULES
ALLOWED_LEGACY_IMPORTS: dict[str, frozenset[str]] = {
    "reader.py": frozenset({"ui.controls", "ui.tokens"}),
}
_SQL_METHODS = frozenset({"execute", "executemany", "executescript"})
_IGNORE_RE = re.compile(r"#\s*(?:type|pyright)\s*:\s*ignore\b", re.IGNORECASE)


def _kernel_modules() -> list[Path]:
    return sorted(p for p in KERNEL.rglob("*.py") if "tests" not in p.relative_to(KERNEL).parts)


def _local_roots() -> set[str]:
    roots = {
        p.stem for p in SRC.iterdir() if (p.is_dir() or p.suffix == ".py") and p.name != "kernel"
    }
    if EXECUTION.is_dir():
        roots |= {p.stem for p in EXECUTION.glob("*.py") if p.stem != "__init__"}
    roots.discard("__pycache__")
    roots.discard("__init__")
    return roots


def test_only_store_and_readonly_readers_run_sql() -> None:
    violations: list[str] = []
    for path in _kernel_modules():
        rel = path.relative_to(KERNEL).as_posix()
        if rel in SQL_OWNERS:
            continue
        tree = ast.parse(path.read_text("utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute) and (
                (func.attr in _SQL_METHODS)
                or (
                    func.attr == "connect"
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "sqlite3"
                )
            ):
                violations.append(f"{rel}:{node.lineno}: {func.attr}()")
    assert violations == [], f"SQL outside kernel.store: {violations}"

    for rel in sorted(READ_ONLY_SQL_MODULES):
        text = (KERNEL / rel).read_text("utf-8")
        assert re.search(r"PRAGMA\s+query_only\s*=\s*(?:ON|1)", text, re.IGNORECASE), (
            f"{rel} opens SQLite without PRAGMA query_only"
        )


def test_kernel_imports_no_legacy_modules_outside_allowlist() -> None:
    legacy_roots = _local_roots()
    violations: list[str] = []
    for path in _kernel_modules():
        rel = path.relative_to(KERNEL).as_posix()
        allowed = ALLOWED_LEGACY_IMPORTS.get(rel, frozenset())
        tree = ast.parse(path.read_text("utf-8"), filename=str(path))
        for node in ast.walk(tree):
            targets: list[str] = []
            if isinstance(node, ast.Import):
                targets = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                targets = [node.module]
            elif (
                isinstance(node, ast.Call)
                and getattr(node.func, "attr", None) == "import_module"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                targets = [node.args[0].value]
            for mod in targets:
                root = mod.split(".", 1)[0]
                if root in legacy_roots and mod not in allowed:
                    lineno = getattr(node, "lineno", 0)
                    violations.append(f"{rel}:{lineno}: {mod}")
    assert violations == [], f"Disallowed legacy imports in src/kernel: {violations}"


def test_kernel_has_zero_type_or_pyright_ignores() -> None:
    violations: list[str] = []
    for path in _kernel_modules():
        rel = path.relative_to(KERNEL).as_posix()
        text = path.read_text("utf-8")
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.COMMENT and _IGNORE_RE.search(tok.string):
                violations.append(f"{rel}:{tok.start[0]}: {tok.string.strip()}")
    assert violations == [], f"type/pyright ignore comments in src/kernel: {violations}"
