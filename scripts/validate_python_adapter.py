"""Offline Python adapter validation; edit the parameters below before running."""

from __future__ import annotations

import json
import sys
from dataclasses import asdict
from pathlib import Path

BENCHMARK = "outputs/taskflow_python/codesense-task-query.jsonl"
PROJECTS_DIR = "evaluation/projects/taskflow"
OUTPUT = "outputs/python_adapter_validation/report.json"


def main() -> int:
    """Inject local paths and serialize the reusable validator's result."""
    root = Path(__file__).resolve().parents[1]
    paths = [Path(value).expanduser() for value in (BENCHMARK, PROJECTS_DIR, OUTPUT)]
    benchmark, projects, output = (
        (path if path.is_absolute() else root / path).resolve() for path in paths
    )
    if output == benchmark or output.is_relative_to(projects):
        raise ValueError("validation output must be outside benchmark and snapshot inputs")
    if output.exists():
        raise FileExistsError(f"refusing to replace existing validation report: {output}")
    sys.path.insert(0, str(root))
    from evaluation.python_adapter_validation import validate_python_benchmark

    result = validate_python_benchmark(benchmark, projects)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as stream:
        json.dump({**asdict(result), "passed": result.passed}, stream, ensure_ascii=False, indent=2)
    print(
        f"validated {result.checked_snapshots} snapshots, {result.checked_files} files, "
        f"{result.checked_symbols} symbols; passed={result.passed}; report: {output}"
    )
    return 0 if result.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
