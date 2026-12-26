"""Deterministic, zero-dependency pytest shard selector using greedy LPT packing.

Partitions pytest test files across ``--shard-count`` CI runners so every test
file runs on **exactly one** shard while balancing runtime evenly:

* When ``--durations-json`` is supplied (a JSON object mapping POSIX relative
  test paths to duration seconds), files are packed by Longest Processing Time
  first (LPT). New test files absent from the JSON fall back to the median
  known duration so byte sizes and seconds are never mixed on the same scale.
* Without ``--durations-json``, files are packed deterministically by file size
  in bytes (a reliable zero-config proxy for test-file weight).

Usage:
    python scripts/select_pytest_shard.py --shard-index 1 --shard-count 4 \\
        --ignore tests/test_browser_security_canary.py
"""

from __future__ import annotations

import argparse
import heapq
import json
import math
import posixpath
import statistics
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

_MIN_DURATION_WEIGHT_S = 0.05


def _normalize_rel_path(raw: str, *, base_dir: Path) -> str:
    """Normalize a Windows or POSIX path string to a clean POSIX path relative to ``base_dir``."""
    slash_norm = raw.replace("\\", "/")
    p = Path(slash_norm)
    if p.is_absolute():
        resolved_base = base_dir.resolve()
        for candidate in (p, p.resolve()):
            try:
                return candidate.relative_to(resolved_base).as_posix()
            except ValueError:
                continue
        return p.as_posix()
    normalized = posixpath.normpath(slash_norm)
    return normalized.removeprefix("./")


def _is_pytest_file(path: Path) -> bool:
    name = path.name
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def discover_test_files(
    tests_dir: Path,
    *,
    base_dir: Path,
    ignore: Sequence[str] = (),
) -> list[str]:
    """Return sorted POSIX relative paths of pytest files under ``tests_dir``."""
    if not tests_dir.is_dir():
        raise FileNotFoundError(f"tests directory does not exist: {tests_dir}")
    resolved_tests = tests_dir.resolve()
    resolved_base = base_dir.resolve()
    ignored = {_normalize_rel_path(item, base_dir=resolved_base) for item in ignore}
    discovered: list[str] = []
    for path in sorted(resolved_tests.rglob("*.py")):
        rel_inside = path.relative_to(resolved_tests)
        if any(part == "__pycache__" or part.startswith(".") for part in rel_inside.parts[:-1]):
            continue
        if not path.is_file() or not _is_pytest_file(path):
            continue
        rel = _normalize_rel_path(str(path), base_dir=resolved_base)
        if rel in ignored:
            continue
        discovered.append(rel)
    discovered.sort()
    return discovered


def load_durations(durations_path: Path, *, base_dir: Path) -> dict[str, float]:
    """Load ``{rel_path: duration_seconds}`` from a JSON object file."""
    raw_text = durations_path.read_text(encoding="utf-8")
    parsed: object = json.loads(raw_text)
    if not isinstance(parsed, dict):
        raise ValueError(f"durations JSON must be an object, got {type(parsed).__name__}")
    durations: dict[str, float] = {}
    for raw_key, raw_val in cast("dict[object, object]", parsed).items():
        if not isinstance(raw_key, str):
            continue
        if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
            continue
        val = float(raw_val)
        if not math.isfinite(val) or val < 0.0:
            continue
        norm_key = _normalize_rel_path(raw_key, base_dir=base_dir)
        durations[norm_key] = val
    return durations


def partition_shards(
    files: Sequence[str],
    *,
    shard_count: int,
    durations: Mapping[str, float] | None = None,
    file_sizes: Mapping[str, int] | None = None,
) -> tuple[list[list[str]], list[float]]:
    """Partition ``files`` into ``shard_count`` balanced shards via greedy LPT.

    Returns ``(shards, loads)`` where ``shards[i]`` is sorted lexicographically
    and ``loads[i]`` is the total assigned weight of shard ``i``.
    """
    if shard_count < 1:
        raise ValueError(f"shard_count must be >= 1, got {shard_count}")

    unique_files = sorted(set(files))
    weights: dict[str, float] = {}
    if durations:
        known = [
            max(_MIN_DURATION_WEIGHT_S, float(durations[f])) for f in unique_files if f in durations
        ]
        fallback_duration = statistics.median(known) if known else 1.0
        for f in unique_files:
            if f in durations:
                weights[f] = max(_MIN_DURATION_WEIGHT_S, float(durations[f]))
            else:
                weights[f] = fallback_duration
    else:
        sizes = file_sizes or {}
        for f in unique_files:
            weights[f] = float(max(1, int(sizes.get(f, 1))))

    # Longest Processing Time first; tie-break lexicographically for determinism.
    ordered = sorted(unique_files, key=lambda f: (-weights[f], f))

    shards: list[list[str]] = [[] for _ in range(shard_count)]
    loads: list[float] = [0.0 for _ in range(shard_count)]
    # Heap entries: (total_load, file_count, shard_idx)
    heap: list[tuple[float, int, int]] = [(0.0, 0, idx) for idx in range(shard_count)]
    heapq.heapify(heap)

    for rel_path in ordered:
        load, count, shard_idx = heapq.heappop(heap)
        shards[shard_idx].append(rel_path)
        new_load = load + weights[rel_path]
        loads[shard_idx] = new_load
        heapq.heappush(heap, (new_load, count + 1, shard_idx))

    for shard in shards:
        shard.sort()
    return shards, loads


def select_shard(
    *,
    tests_dir: Path,
    base_dir: Path,
    shard_index: int,
    shard_count: int,
    ignore: Sequence[str] = (),
    durations_json: Path | None = None,
) -> tuple[list[str], list[list[str]], list[float], bool]:
    """Discover tests, pack across ``shard_count`` shards, and return shard ``shard_index``.

    Returns ``(selected_files, all_shards, shard_loads, used_durations)``.
    """
    if shard_count < 1:
        raise ValueError(f"--shard-count must be >= 1, got {shard_count}")
    if shard_index < 1 or shard_index > shard_count:
        raise ValueError(f"--shard-index must be between 1 and {shard_count}, got {shard_index}")

    resolved_base = base_dir.resolve()
    files = discover_test_files(tests_dir, base_dir=resolved_base, ignore=ignore)
    durations: dict[str, float] | None = None
    file_sizes: dict[str, int] | None = None
    if durations_json is not None:
        loaded = load_durations(durations_json, base_dir=resolved_base)
        if loaded:
            durations = loaded
    used_durations = bool(durations)
    if not used_durations:
        file_sizes = {rel: (resolved_base / rel).stat().st_size for rel in files}

    shards, loads = partition_shards(
        files,
        shard_count=shard_count,
        durations=durations,
        file_sizes=file_sizes,
    )
    return shards[shard_index - 1], shards, loads, used_durations


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Select a balanced, deterministic shard of pytest test files."
    )
    parser.add_argument(
        "--shard-index",
        type=int,
        required=True,
        help="1-based shard index (1..shard-count).",
    )
    parser.add_argument(
        "--shard-count",
        type=int,
        required=True,
        help="Total number of shards (>= 1).",
    )
    parser.add_argument(
        "--tests-dir",
        type=Path,
        default=Path("tests"),
        help="Root directory to scan for pytest files (default: tests).",
    )
    parser.add_argument(
        "--ignore",
        action="append",
        default=[],
        help="Relative test file path to exclude (repeatable).",
    )
    parser.add_argument(
        "--durations-json",
        type=Path,
        default=None,
        help="Optional JSON mapping {relative_test_path: seconds} for LPT packing.",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Write per-shard balance summary to stderr.",
    )
    parser.add_argument(
        "-0",
        "--null",
        action="store_true",
        help="Separate output paths with NUL bytes instead of newlines.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    base_dir = Path.cwd().resolve()
    raw_tests_dir = args.tests_dir if args.tests_dir.is_absolute() else (base_dir / args.tests_dir)
    tests_dir = raw_tests_dir.resolve()
    try:
        selected, shards, loads, used_durations = select_shard(
            tests_dir=tests_dir,
            base_dir=base_dir,
            shard_index=args.shard_index,
            shard_count=args.shard_count,
            ignore=args.ignore,
            durations_json=args.durations_json,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.summary:
        unit = "s" if used_durations else "B"
        parts = [
            f"shard {idx + 1}/{args.shard_count}: {len(shard)} files ({loads[idx]:.1f}{unit})"
            for idx, shard in enumerate(shards)
        ]
        print(" | ".join(parts), file=sys.stderr)

    sep = "\0" if args.null else "\n"
    if selected:
        sys.stdout.write(sep.join(selected) + sep)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
