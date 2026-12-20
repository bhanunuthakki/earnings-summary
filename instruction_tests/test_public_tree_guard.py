import os
import subprocess
import zipfile
from io import BytesIO
from pathlib import Path

import pytest

import execution.verify_public_tree as public_guard
from execution.verify_public_tree import (
    audit_public_refs,
    content_violation_categories,
    forbidden_path_category,
    verify,
)


def _git_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


def _git(repo_root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        check=True,
        capture_output=True,
        text=True,
        env=_git_env(),
    ).stdout.strip()


def _init_repo(repo_root: Path) -> None:
    subprocess.run(
        ["git", "init", "--quiet", "--initial-branch=main", str(repo_root)],
        check=True,
        env=_git_env(),
    )
    _git(repo_root, "config", "user.email", "test@example.invalid")
    _git(repo_root, "config", "user.name", "Public Boundary Test")


def _commit(repo_root: Path, message: str) -> None:
    _git(repo_root, "add", "--all")
    _git(repo_root, "commit", "--quiet", "-m", message)


def _workbook(shared_strings: str) -> bytes:
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("xl/sharedStrings.xml", shared_strings)
    return buffer.getvalue()


# --- Pure classification: path and content rules without a Git repository. ---


@pytest.mark.parametrize(
    ("relative", "expected"),
    [
        ("notes/portfolio.private.md", "private-markdown"),
        ("dcf/public-model.xlsx", None),
        ("reports/public-brief.md", None),
        ("micro_thesis/holdings/sample.json", None),
        ("docs/operator.md", None),
        ("notes.md", None),
    ],
)
def test_forbidden_path_category(relative: str, expected: str | None) -> None:
    assert forbidden_path_category(relative) == expected


_TOKENS = [
    "sk-" + "abcdefghij" + "klmnopqrst" + "uvwxyz123456",
    "sk-ant-" + "a" * 24,
    "sk-or-" + "b" * 24,
    "sk_live_" + "c" * 20,
    "rk_live_" + "d" * 20,
    "whsec_" + "e" * 20,
    "lin_api_" + "f" * 24,
    "123456789:" + "g" * 35,
]

_PRIVATE_FACTS = [
    "Cost basis: $123",
    "position value: $123",
    "position size: $123",
    "quantity: 100",
    "shares: 100",
    "cost basis: 123",
    "account balance: 123",
]

_CONTENT_CASES: list[tuple[str, bytes, set[str]]] = [
    # Sanitized research and public portfolio weights are allowed.
    ("dcf/public-model.xlsx", _workbook("<sst><si><t>Public revenue model</t></si></sst>"), set()),
    ("reports/public-brief.md", b"Public company research from public filings.\n", set()),
    (
        "micro_thesis/holdings/sample.json",
        b'{"ticker": "EXAMPLE", "thesis": "Public research"}\n',
        set(),
    ),
    ("micro_thesis/holdings/sample.json", b'{"ticker": "X", "weight": 0.08}\n', set()),
    ("reports/public-brief.md", b"position size: 8%\n", set()),
    # Account-level facts are rejected in briefs, holdings research, and operator docs.
    *[
        ("reports/public-brief.md", f"{fact}\n".encode(), {"account-level-fact"})
        for fact in _PRIVATE_FACTS
    ],
    (
        "micro_thesis/holdings/sample.json",
        b'{"ticker": "EXAMPLE", "cost_basis": 123}\n',
        {"account-level-fact"},
    ),
    ("docs/operator.md", b"account id: 7\n", {"account-level-fact"}),
    # High-confidence secrets are rejected even on an "example" line.
    ("notes.md", f"example token: {_TOKENS[0]}\n".encode(), {"credential-material"}),
    *[
        ("notes.md", f"leaked: {token}\n".encode(), {"credential-material"})
        for token in _TOKENS[1:]
    ],
    # Generic credential assignments: placeholders pass, unquoted real values fail.
    ("notes.md", ("api" + '_key = "placeholder-value-123"\n').encode(), set()),
    (
        "notes.md",
        ("pass" + "word=" + "Ultra" + "Secret" + "Value123\n").encode(),
        {"credential-material"},
    ),
    # Opaque private formats cannot be scanned and are rejected.
    *[
        (f"artifact{suffix}", b"opaque\x00content", {"unscannable-private-artifact"})
        for suffix in (".docx", ".pdf", ".zip", ".db", ".sqlite")
    ],
    # Luhn-valid card numbers are rejected; non-Luhn numbers are ignored.
    ("notes/card.md", b"card 4111 1111 1111 1111\n", {"payment-card"}),
    ("notes/table.md", b"id 4111-1111-1111-1112\n", set()),
]


@pytest.mark.parametrize(
    ("relative", "data", "expected"),
    _CONTENT_CASES,
    ids=[f"{index}-{case[0]}" for index, case in enumerate(_CONTENT_CASES)],
)
def test_content_violation_categories(relative: str, data: bytes, expected: set[str]) -> None:
    assert forbidden_path_category(relative) is None
    assert content_violation_categories(relative, data) == expected


# --- Real Git: working-tree discovery and history audits. ---


def test_forbidden_markdown_path_is_never_exempt(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    private_note = tmp_path / "notes" / "portfolio.private.md"
    private_note.parent.mkdir()
    private_note.write_text("private operator note\n", encoding="utf-8")
    _commit(tmp_path, "add private note")

    assert verify(tmp_path) == ["forbidden path: notes/portfolio.private.md"]


@pytest.fixture(scope="module")
def all_refs_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One public main, one private branch, and one extra public branch (read-only)."""
    repo = tmp_path_factory.mktemp("all_refs")
    _init_repo(repo)
    (repo / "README.md").write_text("public\n", encoding="utf-8")
    _commit(repo, "public root")

    _git(repo, "switch", "--quiet", "-c", "private-work")
    holdings = repo / "micro_thesis" / "holdings" / "sample.json"
    holdings.parent.mkdir(parents=True)
    holdings.write_text('{"account_balance": 123}\n', encoding="utf-8")
    _commit(repo, "private branch")

    _git(repo, "switch", "--quiet", "main")
    _git(repo, "switch", "--quiet", "-c", "second-branch")
    (repo / "note.md").write_text("also public\n", encoding="utf-8")
    _commit(repo, "second public branch")
    _git(repo, "switch", "--quiet", "main")
    return repo


def test_all_ref_audit_reports_categories_without_paths(all_refs_repo: Path) -> None:
    summary = audit_public_refs(all_refs_repo)

    assert summary == {"account-level-fact": {"files": 1, "refs": 1}}
    assert "sample.json" not in repr(summary)


def test_all_ref_audit_classifies_repeated_blobs_once(
    all_refs_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, bytes]] = []

    def record_classification(relative: str, data: bytes) -> set[str]:
        calls.append((relative, data))
        return set()

    monkeypatch.setattr(public_guard, "content_violation_categories", record_classification)

    assert audit_public_refs(all_refs_repo) == {}
    assert calls.count(("README.md", b"public\n")) == 1


def test_deleted_tracked_files_are_ignored_but_untracked_files_are_scanned(
    tmp_path: Path,
) -> None:
    _init_repo(tmp_path)
    tracked = tmp_path / "notes" / "tracked.md"
    tracked.parent.mkdir()
    tracked.write_text("account id: 7\n", encoding="utf-8")
    _commit(tmp_path, "track private note")
    tracked.unlink()

    untracked = tmp_path / "notes" / "untracked.md"
    untracked.parent.mkdir(parents=True, exist_ok=True)
    untracked.write_text("account id: 8\n", encoding="utf-8")

    assert verify(tmp_path) == ["account-level-fact in: notes/untracked.md"]


def test_outgoing_history_rejects_private_material_removed_from_final_tree(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    note = tmp_path / "note.md"
    note.write_text("public\n", encoding="utf-8")
    _commit(tmp_path, "public base")
    base = _git(tmp_path, "rev-parse", "HEAD")
    note.write_text("account balance: 123\n", encoding="utf-8")
    _commit(tmp_path, "private intermediate")
    note.write_text("public\n", encoding="utf-8")
    _commit(tmp_path, "remove private material")

    assert verify(tmp_path) == []
    assert public_guard.audit_outgoing_history(tmp_path, base) == {
        "account-level-fact": {"files": 1, "refs": 1}
    }


def test_outgoing_history_requires_a_valid_base(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    (tmp_path / "README.md").write_text("public\n", encoding="utf-8")
    _commit(tmp_path, "public root")
    with pytest.raises(subprocess.CalledProcessError):
        public_guard.audit_outgoing_history(tmp_path, "missing-base")


def test_push_scan_reuses_only_identical_path_and_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(tmp_path)
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "unchanged.md").write_text("Public research.\n", encoding="utf-8")
    _commit(tmp_path, "baseline")
    base = _git(tmp_path, "rev-parse", "HEAD")
    removed = reports / "removed.md"
    removed.write_text("Cost basis: $123\n", encoding="utf-8")
    changed = reports / "changed.md"
    changed.write_text("Cost basis: $123\n", encoding="utf-8")
    _commit(tmp_path, "transient private fact")
    removed.unlink()
    _commit(tmp_path, "remove private fact")
    changed.write_text("Public research.\n", encoding="utf-8")
    (reports / "untracked.md").write_text("Cost basis: $123\n", encoding="utf-8")
    fixtures = tmp_path / "tests"
    fixtures.mkdir()
    (fixtures / "synthetic.md").write_text("Cost basis: $123\n", encoding="utf-8")
    expected = (verify(tmp_path), public_guard.audit_outgoing_history(tmp_path, base))
    original = public_guard.content_violation_categories
    calls: list[tuple[str, bytes]] = []

    def classify(relative: str, data: bytes) -> set[str]:
        calls.append((relative, data))
        return original(relative, data)

    monkeypatch.setattr(public_guard, "content_violation_categories", classify)
    assert public_guard.verify_push_candidate(tmp_path, base) == expected
    assert calls.count(("reports/unchanged.md", b"Public research.\n")) == 1
    assert expected[0] == ["account-level-fact in: reports/untracked.md"]
    assert expected[1] == {"account-level-fact": {"files": 3, "refs": 2}}
