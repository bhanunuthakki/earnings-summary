"""Unit and live-repo verification tests for ``scripts/select_pytest_shard.py``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts import select_pytest_shard as sharder

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_partition_shards_is_exact_disjoint_and_deterministic() -> None:
    files = [f"tests/test_mod_{i:02d}.py" for i in range(25)]
    sizes = {f: (i * 37 + 13) % 1000 + 50 for i, f in enumerate(files)}

    shards_a, loads_a = sharder.partition_shards(files, shard_count=4, file_sizes=sizes)
    shards_b, loads_b = sharder.partition_shards(
        list(reversed(files)), shard_count=4, file_sizes=sizes
    )

    assert shards_a == shards_b
    assert loads_a == loads_b

    seen: set[str] = set()
    for shard in shards_a:
        assert shard == sorted(shard)
        assert not (seen & set(shard)), "duplicate test file across shards"
        seen.update(shard)
    assert seen == set(files)


def test_partition_shards_lpt_balances_skewed_durations() -> None:
    durations = {
        "tests/test_huge_1.py": 100.0,
        "tests/test_huge_2.py": 95.0,
        "tests/test_med_1.py": 45.0,
        "tests/test_med_2.py": 40.0,
        "tests/test_med_3.py": 35.0,
        "tests/test_small_1.py": 15.0,
        "tests/test_small_2.py": 10.0,
        "tests/test_small_3.py": 10.0,
    }
    shards, loads = sharder.partition_shards(list(durations), shard_count=3, durations=durations)
    assert sum(len(s) for s in shards) == len(durations)
    # Total weight is 350.0 across 3 shards (~116.7 ideal). LPT keeps max load <= 130.
    assert max(loads) <= 130.0
    assert min(loads) >= 100.0


def test_unknown_file_uses_median_duration_not_byte_scale() -> None:
    durations = {
        "tests/test_a.py": 10.0,
        "tests/test_b.py": 20.0,
        "tests/test_c.py": 30.0,
    }
    files = [*durations.keys(), "tests/test_brand_new.py"]
    shards, loads = sharder.partition_shards(
        files,
        shard_count=2,
        durations=durations,
        file_sizes={"tests/test_brand_new.py": 999_999},
    )
    # Median of [10, 20, 30] is 20.0 -> total load = 80.0 -> exact 40.0 / 40.0 split!
    assert sorted(loads) == [40.0, 40.0]
    assert sum(len(s) for s in shards) == 4


def test_more_shards_than_files_leaves_trailing_shards_empty() -> None:
    files = ["tests/test_one.py", "tests/test_two.py"]
    shards, _loads = sharder.partition_shards(files, shard_count=5)
    assert sum(len(s) for s in shards) == 2
    assert sum(1 for s in shards if not s) == 3


def test_cli_discovers_ignores_and_validates_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_alpha.py").write_text("x = 1\n", encoding="utf-8")
    (tests_dir / "beta_test.py").write_text("x = 1\n" * 100, encoding="utf-8")
    (tests_dir / "test_skip.py").write_text("x = 1\n", encoding="utf-8")
    (tests_dir / "helper_utils.py").write_text("x = 1\n", encoding="utf-8")

    durations_file = tmp_path / "durations.json"
    durations_file.write_text(
        json.dumps({"./tests/test_alpha.py": 5.0, "tests/beta_test.py": 15.0}),
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    out_all: list[str] = []
    for shard_idx in (1, 2):
        rc = sharder.main(
            [
                "--shard-index",
                str(shard_idx),
                "--shard-count",
                "2",
                "--ignore",
                "./tests/test_skip.py",
                "--durations-json",
                str(durations_file),
                "--summary",
            ]
        )
        assert rc == 0
        captured = capsys.readouterr()
        assert "shard 1/2" in captured.err
        out_all.extend(line for line in captured.out.splitlines() if line)

    assert sorted(out_all) == ["tests/beta_test.py", "tests/test_alpha.py"]

    # Out-of-range shard index fails loudly with exit code 2.
    assert sharder.main(["--shard-index", "3", "--shard-count", "2"]) == 2
    assert sharder.main(["--shard-index", "0", "--shard-count", "2"]) == 2


def test_live_repo_four_way_shard_covers_all_tests_evenly() -> None:
    """Smoke-check 4-way sharding over the live 1,250+ file tests/ tree."""
    ignore = ("tests/test_browser_security_canary.py",)
    all_files = sharder.discover_test_files(REPO_ROOT / "tests", base_dir=REPO_ROOT, ignore=ignore)
    assert len(all_files) >= 1200

    combined: list[str] = []
    shard_counts: list[int] = []
    loads_seen: list[float] = []
    for idx in range(1, 5):
        selected, _shards, loads, used_durations = sharder.select_shard(
            tests_dir=REPO_ROOT / "tests",
            base_dir=REPO_ROOT,
            shard_index=idx,
            shard_count=4,
            ignore=ignore,
        )
        assert not used_durations
        combined.extend(selected)
        shard_counts.append(len(selected))
        loads_seen = loads

    assert len(combined) == len(all_files)
    assert set(combined) == set(all_files)
    assert "tests/test_browser_security_canary.py" not in combined
    # Byte-weight LPT should keep max/min load within 1% across 4 shards!
    assert max(loads_seen) / min(loads_seen) < 1.05
    assert min(shard_counts) >= 250


def test_windows_separators_empty_durations_dotdirs_and_dir_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Adversarial review #5 & #12: Windows backslash paths, empty durations JSON
    byte-weight fallback, dot-prefixed directory exclusion, and directory error handling."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    hidden = tests_dir / ".hidden"
    hidden.mkdir()
    (hidden / "test_ignored_hidden.py").write_text("x = 1\n", encoding="utf-8")
    (tests_dir / "test_small.py").write_text("x = 1\n", encoding="utf-8")
    (tests_dir / "test_large.py").write_text("x = 1\n" * 500, encoding="utf-8")
    (tests_dir / "test_skip.py").write_text("x = 1\n", encoding="utf-8")

    empty_durations = tmp_path / "empty.json"
    empty_durations.write_text("{}", encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    # 1. Empty durations JSON falls back to byte sizes and prints unit 'B'
    rc = sharder.main(
        [
            "--shard-index",
            "1",
            "--shard-count",
            "2",
            "--ignore",
            "tests\\test_skip.py",
            "--durations-json",
            str(empty_durations),
            "--summary",
        ]
    )
    assert rc == 0
    cap = capsys.readouterr()
    assert "B)" in cap.err
    assert "test_ignored_hidden.py" not in cap.out
    assert "test_skip.py" not in cap.out

    # 2. Windows-style backslash keys in durations JSON match POSIX discovered paths
    win_durations = tmp_path / "win.json"
    win_durations.write_text(
        json.dumps({"tests\\test_small.py": 2.0, "tests\\test_large.py": 10.0}),
        encoding="utf-8",
    )
    selected, _shards, loads, used_durations = sharder.select_shard(
        tests_dir=tests_dir,
        base_dir=tmp_path,
        shard_index=1,
        shard_count=2,
        ignore=("tests\\test_skip.py",),
        durations_json=win_durations,
    )
    assert used_durations is True
    assert sorted(loads) == [2.0, 10.0]
    assert selected in (["tests/test_large.py"], ["tests/test_small.py"])

    # 3. Passing a directory to --durations-json exits cleanly with code 2 (no traceback)
    assert (
        sharder.main(
            ["--shard-index", "1", "--shard-count", "2", "--durations-json", str(tmp_path)]
        )
        == 2
    )
