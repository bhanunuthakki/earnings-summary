"""Repository rules converted from prose into executable static and schema checks.

Each test names the replacement in its failure message, so the rule needs no prose copy.
Standard library and repository text only: no kernel fixtures and no database.
"""

from __future__ import annotations

import ast
import datetime as dt
import json
import re
import shlex
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parents[1]
KERNEL = ROOT / "src" / "kernel"
PYTHON_ROOTS = ("src", "execution", "instruction_tests", ".github/scripts")
KIT_PRIMITIVES = ("k-btn", "k-pill", "k-chip", "k-well", "k-card")
HOLDING_COMPARATORS = frozenset({"lt", "le", "gt", "ge", "eq", "<", "<=", ">", ">="})
SOFT_PREDICATE_TYPES = frozenset(
    {
        "metric_threshold",
        "series_below",
        "series_above",
        "series_decel",
        "trajectory",
        "compound",
    }
)
EXPRESSION_OPERATIONS = frozenset(
    {
        "level",
        "ttm_ratio",
        "yoy_pp",
        "difference",
        "ttm_fcf_margin",
        "yoy_growth",
        "rule_of_40",
        "delta",
        "yoy_decel_bps",
        "trend",
    }
)


def _python_files() -> list[Path]:
    return sorted(
        path
        for root in PYTHON_ROOTS
        if (ROOT / root).is_dir()
        for path in (ROOT / root).rglob("*.py")
    )


def _kernel_modules() -> list[Path]:
    return sorted([*KERNEL.glob("*.py"), *KERNEL.glob("skills/**/scripts/*.py")])


def _module(path: Path) -> str:
    """``llm.py``, or ``skills/<name>/scripts/<file>.py``: a script never passes for a module."""
    return path.relative_to(KERNEL).as_posix()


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
        _module(path)
        for path in _kernel_modules()
        if _module(path) != "llm.py" and provider.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == [], (
        "Call kernel.llm.complete (or kernel.llm.gemini inside the model eval) and record "
        f"the attempt with kernel.llm.record; no provider client outside llm.py: {offenders}"
    )


def test_reader_pages_take_colour_and_tokens_from_reader_style() -> None:
    raw_colour = re.compile(r"#[0-9a-fA-F]{3,8}\b(?=[^\n]*[;}])|\b(?:rgba?|hsla?)\(")
    offenders: list[str] = []
    for path in _kernel_modules():
        if _module(path) == "reader_style.py":
            continue
        text = path.read_text(encoding="utf-8")
        if "<style" not in text and "_CSS" not in text:
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if raw_colour.search(line) or ":root" in line or "backdrop-filter" in line:
                offenders.append(f"{_module(path)}:{number}")
    assert offenders == [], (
        "Use a palette variable from kernel.reader_style.palette_css (add the token there "
        f"once); pages do not define colours, :root tokens or glass effects: {offenders}"
    )


def test_reader_pages_do_not_shadow_kit_primitives() -> None:
    primitive_re = re.compile(
        r"\.(?:"
        + "|".join(re.escape(cls) for cls in KIT_PRIMITIVES)
        + r")(?:-[a-z0-9_-]+)?[^{;\n]*\{"
    )
    offenders: list[str] = []
    for path in _kernel_modules():
        if _module(path) == "reader_style.py":
            continue
        text = path.read_text(encoding="utf-8")
        if "<style" not in text and "_CSS" not in text:
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if primitive_re.search(line):
                offenders.append(f"{_module(path)}:{number}")
    assert offenders == [], (
        "Use kit primitives (.k-btn, .k-pill, .k-chip, .k-well, .k-card) from "
        f"kernel.reader_style without redefining or shadowing them: {offenders}"
    )


def test_every_scheduled_task_matches_the_machine_schedule_registry() -> None:
    registry_path = KERNEL / "schedule" / "registry.json"
    raw: object = json.loads(registry_path.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    registry = cast(dict[str, object], raw)
    assert registry.get("timezone") == "America/Los_Angeles"
    tasks_obj = registry.get("tasks")
    assert isinstance(tasks_obj, dict)
    registered = cast(dict[str, dict[str, object]], tasks_obj)

    xml_paths = sorted((KERNEL / "schedule").glob("*.task.xml"))
    xml_names = {p.name.removesuffix(".task.xml") for p in xml_paths}
    assert xml_names == set(registered), (
        "Keep src/kernel/schedule/registry.json in sync with src/kernel/schedule/*.task.xml: "
        f"{sorted(xml_names ^ set(registered))}"
    )

    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    for path in xml_paths:
        name = path.name.removesuffix(".task.xml")
        spec = registered[name]
        tree = ET.parse(path)
        root = tree.getroot()
        start = root.findtext(".//t:StartBoundary", default="", namespaces=ns)
        assert start.endswith(f"T{spec['start_time']}"), f"{name}: StartBoundary={start!r}"
        limit = root.findtext(".//t:ExecutionTimeLimit", default="", namespaces=ns)
        assert limit == spec["execution_time_limit"], f"{name}: ExecutionTimeLimit={limit!r}"
        logon = root.findtext(".//t:LogonType", default="", namespaces=ns)
        assert logon == spec["logon_type"], f"{name}: LogonType={logon!r}"
        policy = root.findtext(".//t:MultipleInstancesPolicy", default="", namespaces=ns)
        assert policy == spec["multiple_instances"], f"{name}: MultipleInstancesPolicy={policy!r}"

    # Verify kernel.loop.protected encodes the exact protected windows in registry.json.
    loop_src = (KERNEL / "loop.py").read_text(encoding="utf-8")
    assert "3 * 60 + 55 <= minutes < 5 * 60 + 5" in loop_src, (
        "kernel.loop.protected daily window must match registry.json (03:55-05:05 PT)"
    )
    assert "now.day == 1 and 19 * 60 + 55 <= minutes < 23 * 60 + 35" in loop_src, (
        "kernel.loop.protected monthly day-1 window must match registry.json (19:55-23:35 PT)"
    )


def _model_and_family(model: str) -> tuple[str, str]:
    """The bare model name and its family, as ``kernel.modeleval.family`` reads them."""
    name = model.strip().rpartition("/")[2].lower()
    return name, "codex" if re.match(r"gpt|codex|o\d", name) else name.partition("-")[0]


def _pinned_model() -> str:
    for node in ast.parse((KERNEL / "llm.py").read_text(encoding="utf-8")).body:
        if (
            isinstance(node, ast.Assign)
            and [t.id for t in node.targets if isinstance(t, ast.Name)] == ["MODEL"]
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            return node.value.value
    raise AssertionError("src/kernel/llm.py must pin MODEL to one string literal")


def test_scheduled_eval_candidate_is_not_the_incumbent_family() -> None:
    schedule = KERNEL / "schedule"
    registry = json.loads((schedule / "registry.json").read_text(encoding="utf-8"))
    entrypoint = str(registry["tasks"]["counterread_eval"]["entrypoint"])
    candidates = re.findall(r"--candidate[ =]+(\S+?)(?=;|\s|$)", entrypoint)
    assert len(candidates) == 1, f"registry.json: one --candidate expected, got {candidates}"

    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    task = ET.parse(schedule / "counterread_eval.task.xml").getroot()
    # run_kernel_eval.bat RUNTIME_DIR CASES_DIR CANDIDATE_MODEL KERNEL_HOME
    arguments = shlex.split(task.findtext(".//t:Exec/t:Arguments", default="", namespaces=ns))
    assert len(arguments) == 4 and arguments[2], (
        f"counterread_eval.task.xml: CANDIDATE_MODEL must be the third argument: {arguments}"
    )

    script = (schedule / "run_kernel_eval.bat").read_text(encoding="utf-8")
    defaults = re.findall(r'(?im)^if "%CANDIDATE%"=="" set "CANDIDATE=([^"\s]+)"', script)
    assert len(defaults) == 1, f"run_kernel_eval.bat: one default CANDIDATE expected: {defaults}"

    pinned, pinned_family = _model_and_family(_pinned_model())
    for source, candidate in (
        ("run_kernel_eval.bat", defaults[0]),
        ("registry.json", candidates[0]),
        ("counterread_eval.task.xml", arguments[2]),
    ):
        name, family = _model_and_family(candidate)
        assert name != pinned and family != pinned_family, (
            f"{source}: the scheduled eval candidate {candidate!r} is the same model or family as "
            f"MODEL {pinned!r} in src/kernel/llm.py, so the eval would compare it with itself"
        )


def test_a_link_target_held_in_a_variable_goes_through_the_reader_anchor() -> None:
    variable_target = re.compile(r"""href=['"]\{""")
    offenders: list[str] = []
    for path in _kernel_modules():
        text = path.read_text(encoding="utf-8")
        helper = range(0)
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.FunctionDef) and (_module(path), node.name) == (
                "reader.py",
                "_anchor",
            ):
                helper = range(node.lineno, (node.end_lineno or node.lineno) + 1)
        offenders += [
            f"{_module(path)}:{number}"
            for number, line in enumerate(text.splitlines(), 1)
            if variable_target.search(line) and number not in helper
        ]
    assert offenders == [], (
        "Build the link with kernel.reader._anchor(target, inner_html, attrs), which drops a "
        "target that is not a reader path, a page anchor or a web address; or write the fixed "
        f"prefix in the href itself (href='/c/{{quote(ticker)}}'): {offenders}"
    )


def test_no_checkout_local_db_default_in_kernel_code() -> None:
    offenders: list[str] = []
    for path in _kernel_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and "portfolio.db" in node.value
            ):
                offenders.append(f"{_module(path)}:{node.lineno}")
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_argument"
            ):
                flags = [
                    arg.value
                    for arg in node.args
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                ]
                if "--db" in flags:
                    for kw in node.keywords:
                        if kw.arg == "default" and not (
                            isinstance(kw.value, ast.Constant) and kw.value.value is None
                        ):
                            offenders.append(f"{_module(path)}:{node.lineno}(--db default)")
    assert offenders == [], (
        "Never default --db to a checkout-local path or reference portfolio.db; "
        f"require an explicit --db path: {offenders}"
    )


def test_no_secret_cli_flags_in_kernel_parsers() -> None:
    secret_tokens = (
        "api-key",
        "api_key",
        "secret",
        "password",
        "token",
        "gemini-key",
        "claude-key",
    )
    offenders: list[str] = []
    for path in _kernel_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_argument"
            ):
                continue
            flags = [
                arg.value
                for arg in node.args
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
            ]
            is_bool_flag = any(
                kw.arg == "action"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value in {"store_true", "store_false"}
                for kw in node.keywords
            )
            if is_bool_flag:
                continue
            for flag in flags:
                low = flag.lower()
                if any(tok in low for tok in secret_tokens):
                    offenders.append(f"{_module(path)}:{node.lineno}({flag})")
    assert offenders == [], (
        "Pass API keys and secrets via environment variables or the external env file, "
        f"never as CLI arguments: {offenders}"
    )


def test_gemini_adapter_enforces_gemini4_transport_contract() -> None:
    llm_text = (KERNEL / "llm.py").read_text(encoding="utf-8")
    tree = ast.parse(llm_text)

    max_out = re.search(r"^GEMINI_MAX_OUTPUT\s*=\s*([0-9_]+)", llm_text, re.MULTILINE)
    assert max_out is not None and int(max_out.group(1).replace("_", "")) >= 32_768, (
        "GEMINI_MAX_OUTPUT in src/kernel/llm.py must stay >= 32,768 for Gemini 4 thinking + decode"
    )
    assert "?key=" not in llm_text and '"x-goog-api-key": key' in llm_text, (
        "Gemini key must be sent only in the x-goog-api-key header, never in the URL"
    )

    gemini_fn = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "gemini"
    )
    gemini_src = ast.get_source_segment(llm_text, gemini_fn) or ""
    for forbidden in ('"temperature"', '"topP"', '"top_p"', '"topK"', '"top_k"'):
        assert forbidden not in gemini_src, (
            f"Omit {forbidden} on Gemini 4 requests in src/kernel/llm.py:gemini()"
        )

    retired_hits = [
        path.relative_to(ROOT).as_posix()
        for path in (*_kernel_modules(), *(KERNEL / "schedule").glob("*"))
        if path.is_file()
        and "gemini-2.5-flash" in path.read_text(encoding="utf-8", errors="ignore")
    ]
    assert retired_hits == [], (
        f"gemini-2.5-flash is retired from active runtime and schedules: {retired_hits}"
    )


def test_reader_binds_loopback_and_enforces_same_origin_post() -> None:
    reader_text = (KERNEL / "reader.py").read_text(encoding="utf-8")
    assert 'ThreadingHTTPServer(("127.0.0.1", port)' in reader_text, (
        "kernel serve must bind strictly to loopback 127.0.0.1"
    )
    assert "0.0.0.0" not in reader_text, "kernel serve must never bind all interfaces (0.0.0.0)"

    tree = ast.parse(reader_text)
    post_fn = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "do_POST"
    )
    post_src = ast.get_source_segment(reader_text, post_fn) or ""
    assert 'self.headers.get("Origin")' in post_src and "Sec-Fetch-Site" in post_src, (
        "reader do_POST must enforce same-origin checks before mutating state"
    )
    get_fn = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "do_GET"
    )
    get_src = ast.get_source_segment(reader_text, get_fn) or ""
    for mutator in (".insert_one(", ".commit(", ".execute("):
        assert mutator not in get_src, f"reader do_GET must stay read-only (found {mutator})"


def test_deploy_and_host_never_run_destructive_git_or_rogue_ssh() -> None:
    offenders: list[str] = []
    for path in _kernel_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.List):
                literals = [
                    elt.value
                    for elt in node.elts
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                ]
                if "clean" in literals and "git" in literals:
                    offenders.append(f"{_module(path)}:{node.lineno}(git clean)")
                if "reset" in literals and "--hard" in literals:
                    offenders.append(f"{_module(path)}:{node.lineno}(git reset --hard)")
                if literals and literals[0] == "ssh" and _module(path) != "host.py":
                    offenders.append(f"{_module(path)}:{node.lineno}(raw ssh outside host.py)")
    assert offenders == [], (
        "Never run git clean or git reset --hard, and route all SSH through kernel.host: "
        f"{offenders}"
    )


def test_etf_module_is_static_snapshot_only() -> None:
    etf_text = (KERNEL / "etf.py").read_text(encoding="utf-8")
    tree = ast.parse(etf_text)
    forbidden_imports = {"requests", "urllib", "http", "yfinance", "httpx", "aiohttp"}
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in forbidden_imports:
                    found.append(alias.name)
        elif (
            isinstance(node, ast.ImportFrom)
            and node.module
            and node.module.split(".")[0] in forbidden_imports
        ):
            found.append(node.module)
    assert found == [], f"ETF collection is retired; src/kernel/etf.py cannot import {found}"
    assert re.search(r"^COMPLETE\s*=\s*0\.98\b", etf_text, re.MULTILINE), (
        "src/kernel/etf.py must keep COMPLETE = 0.98 partial-snapshot threshold"
    )
    assert "missing_weights" in etf_text and "raw_value is None" in etf_text, (
        "src/kernel/etf.py must never coerce missing holding weights (None) to 0.0"
    )


def test_yfinance_writes_series_only_never_facts() -> None:
    market_text = (KERNEL / "market.py").read_text(encoding="utf-8")
    tree = ast.parse(market_text)
    fact_writes: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in {"add_facts", "insert_fact"}:
                fact_writes.append(node.lineno)
            if node.func.attr == "insert_one" and node.args:
                first = node.args[0]
                if isinstance(first, ast.Constant) and first.value == "facts":
                    fact_writes.append(node.lineno)
    assert fact_writes == [], (
        "yfinance observations in src/kernel/market.py belong in series only, never facts: "
        f"{fact_writes}"
    )


def test_agents_md_stays_within_minimal_budget() -> None:
    agents = ROOT / "AGENTS.md"
    size = agents.stat().st_size
    assert size <= 1000, (
        f"AGENTS.md is {size} bytes (budget <= 1000 bytes). Enforce new rules as deterministic "
        "checks in instruction_tests/test_repo_rules.py or place human/chat runbooks outside "
        "AGENTS.md rather than growing root prompt prose."
    )


def _check_expression(expr: object, where: str, errors: list[str]) -> None:
    if not isinstance(expr, dict):
        errors.append(f"{where}: expression must be an object")
        return
    expr_dict = cast(dict[str, object], expr)
    op = expr_dict.get("operation", "level")
    if not isinstance(op, str) or op not in EXPRESSION_OPERATIONS:
        errors.append(f"{where}: unsupported expression operation {op!r}")
        return
    for child_key in ("input", "numerator", "denominator", "left", "right"):
        if child_key in expr_dict:
            _check_expression(expr_dict[child_key], f"{where}.{child_key}", errors)


def test_tracked_holdings_json_conform_to_schema() -> None:
    holdings_dir = ROOT / "micro_thesis" / "holdings"
    errors: list[str] = []
    for path in sorted(holdings_dir.glob("*.json")):
        raw: object = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            errors.append(f"{path.name}: root must be a JSON object")
            continue
        doc = cast(dict[str, object], raw)
        if doc.get("schema_version") != 2:
            errors.append(f"{path.name}: schema_version must be 2")
        if doc.get("ticker") != path.stem.upper():
            errors.append(f"{path.name}: ticker must match filename ({path.stem.upper()})")
        for required_str in ("name", "thesis", "verdict"):
            val = doc.get(required_str)
            if not isinstance(val, str) or not val.strip():
                errors.append(f"{path.name}: missing non-empty {required_str}")
        updated = doc.get("last_updated")
        if not isinstance(updated, str):
            errors.append(f"{path.name}: last_updated must be an ISO date string")
        else:
            try:
                dt.date.fromisoformat(updated)
            except ValueError:
                errors.append(f"{path.name}: invalid ISO last_updated {updated!r}")

        seen_ids: set[str] = set()
        for key in ("break_rules", "business_model_rules"):
            rules_obj = doc.get(key, [])
            if not isinstance(rules_obj, list):
                errors.append(f"{path.name}: {key} must be a list")
                continue
            for idx, entry in enumerate(cast(list[object], rules_obj)):
                where = f"{path.name}:{key}[{idx}]"
                if not isinstance(entry, dict):
                    errors.append(f"{where}: rule must be an object")
                    continue
                rule = cast(dict[str, object], entry)
                rule_id = rule.get("rule_id")
                if not isinstance(rule_id, str) or not rule_id.strip():
                    errors.append(f"{where}: missing rule_id")
                elif rule_id in seen_ids:
                    errors.append(f"{where}: duplicate rule_id {rule_id!r}")
                else:
                    seen_ids.add(rule_id)
                comp = rule.get("comparator")
                if not isinstance(comp, str) or comp not in HOLDING_COMPARATORS:
                    errors.append(f"{where}: invalid comparator {comp!r}")
                threshold = rule.get("threshold")
                if isinstance(threshold, bool) or not isinstance(threshold, int | float):
                    errors.append(f"{where}: numeric threshold required")
                unit = rule.get("unit")
                if not isinstance(unit, str) or not unit.strip():
                    errors.append(f"{where}: non-empty unit required")
                periods = rule.get("consecutive_periods")
                if (
                    isinstance(periods, bool)
                    or not isinstance(periods, int)
                    or not 1 <= periods <= 12
                ):
                    errors.append(f"{where}: consecutive_periods must be integer 1..12")
                if "metric_expression" in rule:
                    _check_expression(
                        rule["metric_expression"], f"{where}.metric_expression", errors
                    )

        soft_obj = doc.get("break_rules_soft", [])
        if not isinstance(soft_obj, list):
            errors.append(f"{path.name}: break_rules_soft must be a list")
            continue
        for idx, entry in enumerate(cast(list[object], soft_obj)):
            where = f"{path.name}:break_rules_soft[{idx}]"
            if isinstance(entry, str):
                if not entry.strip():
                    errors.append(f"{where}: prose soft rule cannot be blank")
                continue
            if not isinstance(entry, dict):
                errors.append(f"{where}: soft rule must be object or non-empty string")
                continue
            item = cast(dict[str, object], entry)
            pred = item.get("predicate")
            if isinstance(pred, dict):
                pred_dict = cast(dict[str, object], pred)
                ptype = pred_dict.get("type")
                if not isinstance(ptype, str) or ptype not in SOFT_PREDICATE_TYPES:
                    errors.append(f"{where}: unsupported soft predicate type {ptype!r}")
                params = pred_dict.get("params")
                if ptype == "metric_threshold" and isinstance(params, dict):
                    _check_expression(
                        cast(dict[str, object], params).get("expression"),
                        f"{where}.params.expression",
                        errors,
                    )
    assert errors == [], "Holdings JSON schema violations:\n" + "\n".join(errors)
