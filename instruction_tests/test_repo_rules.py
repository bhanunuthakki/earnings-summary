"""Repository rules that were prose in AGENTS.md, the directives and the design skill.

Each test names the replacement in its failure message, so the rule needs no prose copy.
Standard library and repository text only: no kernel fixtures and no database.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KERNEL = ROOT / "src" / "kernel"
PYTHON_ROOTS = ("src", "execution", "instruction_tests", ".github/scripts")


def _python_files() -> list[Path]:
    return sorted(
        path
        for root in PYTHON_ROOTS
        if (ROOT / root).is_dir()
        for path in (ROOT / root).rglob("*.py")
    )


def _kernel_modules() -> list[Path]:
    return sorted(KERNEL.glob("*.py"))


def test_no_type_ignore_comments() -> None:
    needle = re.compile(r"#\s*type:\s*" + "ignore")
    offenders = [
        f"{path.relative_to(ROOT)}:{number}"
        for path in _python_files()
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if needle.search(line)
    ]
    assert offenders == [], (
        "Remove the suppression. At a JSON or external-data boundary, narrow with "
        f"isinstance and then one typing.cast: {offenders}"
    )


def test_llm_providers_are_reached_only_through_kernel_llm() -> None:
    provider = re.compile(
        r"^\s*(?:import|from)\s+(?:anthropic|openai|google\.generativeai|google\.genai|"
        r"mistralai|cohere|ollama|litellm)\b"
        r"|api\.anthropic\.com|api\.openai\.com|openrouter\.ai|generativelanguage\.googleapis"
        r"|which\(\s*[\"']claude[\"']",
        re.MULTILINE,
    )
    offenders = [
        path.name
        for path in _kernel_modules()
        if path.name != "llm.py" and provider.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == [], (
        "Call kernel.llm.complete (or kernel.llm.gemini inside the model eval) and record "
        f"the attempt with kernel.llm.record; no provider client outside llm.py: {offenders}"
    )


def test_reader_pages_take_colour_and_tokens_from_reader_style() -> None:
    raw_colour = re.compile(r"#[0-9a-fA-F]{3,8}\b(?=[^\n]*[;}])|\b(?:rgba?|hsla?)\(")
    offenders: list[str] = []
    for path in _kernel_modules():
        if path.name == "reader_style.py":
            continue
        text = path.read_text(encoding="utf-8")
        if "<style" not in text and "_CSS" not in text:
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if raw_colour.search(line) or ":root" in line or "backdrop-filter" in line:
                offenders.append(f"{path.name}:{number}")
    assert offenders == [], (
        "Use a palette variable from kernel.reader_style.palette_css (add the token there "
        f"once); pages do not define colours, :root tokens or glass effects: {offenders}"
    )


def test_every_scheduled_task_has_a_row_in_the_quota_registry() -> None:
    registry = (ROOT / "directives" / "llm_quota_scheduling.md").read_text(encoding="utf-8")
    rows = set(re.findall(r"^\|\s*`([a-z_]+)`\s*\|", registry, re.MULTILINE))
    tasks = {
        path.name.removesuffix(".task.xml") for path in (KERNEL / "schedule").glob("*.task.xml")
    }
    assert tasks == rows, (
        "Add or remove the job's row in the window registry of "
        f"directives/llm_quota_scheduling.md in the same change: {sorted(tasks ^ rows)}"
    )


def test_a_link_target_held_in_a_variable_goes_through_the_reader_anchor() -> None:
    variable_target = re.compile(r"""href=['"]\{""")
    offenders: list[str] = []
    for path in _kernel_modules():
        text = path.read_text(encoding="utf-8")
        helper = range(0)
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.FunctionDef) and (path.name, node.name) == (
                "reader.py",
                "_anchor",
            ):
                helper = range(node.lineno, (node.end_lineno or node.lineno) + 1)
        offenders += [
            f"{path.name}:{number}"
            for number, line in enumerate(text.splitlines(), 1)
            if variable_target.search(line) and number not in helper
        ]
    assert offenders == [], (
        "Build the link with kernel.reader._anchor(target, inner_html, attrs), which drops a "
        "target that is not a reader path, a page anchor or a web address; or write the fixed "
        f"prefix in the href itself (href='/c/{{quote(ticker)}}'): {offenders}"
    )
