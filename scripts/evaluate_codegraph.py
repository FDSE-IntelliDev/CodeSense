"""Manual debugging entry for the native CodeGraph search benchmark."""

from __future__ import annotations

import sys
from pathlib import Path

# Edit only this block for a run; relative data paths are repository-relative.
BENCHMARK = "outputs/open_swe_traces/codesense-task-query.jsonl"
BENCHMARK = "outputs/taskflow_python/codesense-task-query-1204.jsonl"
BENCHMARK = "outputs/locbench/locbench_v1_benchmark_raw.jsonl"
CODEGRAPH_BIN = "codegraph"
CODEGRAPH_VERSION = "1.6.2"
PROJECTS_DIR = "evaluation/projects"
SOURCE_SCOPE = "native"
EXCLUDE_KINDS: tuple[str, ...] = ()
RAW_QUERY_LIMIT = 0
OUTPUT = "evaluation/codegraph/outputs/native/codegraph-evaluation-locbench.json"
ALIGNED_OUTPUT = "evaluation/codegraph/outputs/aligned/codegraph-aligned-evaluation-locbench.json"
QUERY_TIMEOUT = 60.0
INDEX_TIMEOUT = 1800.0
SEARCH_LIMIT = 20
METRIC_CUTOFFS = (1, 5, 10, 20)
QUERY_LIMIT = 0
INCLUDE_TEST_FILES = False
REBUILD_INDEX = False


def main() -> int:
    """Forward edited values to the baseline objects without doing retrieval here."""
    if not isinstance(CODEGRAPH_VERSION, str) or not CODEGRAPH_VERSION.strip():
        raise ValueError("fill CODEGRAPH_VERSION with the installed exact version")
    root = Path(__file__).resolve().parents[1]
    # Direct script execution otherwise resolves scripts/evaluation.py as the package.
    if str(root) in sys.path:
        sys.path.remove(str(root))
    sys.path.insert(0, str(root))
    from evaluation.codegraph.adapter import CodeGraphAdapter
    from evaluation.codegraph.index import CodeGraphIndexManager
    from evaluation.codegraph.runner import CodeGraphRunner
    from evaluation.retrieval_metrics import normalise_metric_cutoffs

    cutoffs = normalise_metric_cutoffs(METRIC_CUTOFFS, limit=SEARCH_LIMIT)
    data_root = root / "evaluation/codegraph"
    output = root / Path(ALIGNED_OUTPUT if SOURCE_SCOPE == "aligned" else OUTPUT).expanduser()
    adapter = CodeGraphAdapter(
        CODEGRAPH_BIN, query_timeout=QUERY_TIMEOUT, index_timeout=INDEX_TIMEOUT
    )
    manager = CodeGraphIndexManager(
        adapter,
        data_root=data_root,
        projects_dir=root / Path(PROJECTS_DIR).expanduser(),
        expected_version=CODEGRAPH_VERSION,
        source_scope=SOURCE_SCOPE,
    )
    runner = CodeGraphRunner(
        adapter,
        manager,
        limit=SEARCH_LIMIT,
        query_limit=QUERY_LIMIT,
        include_test_files=INCLUDE_TEST_FILES,
        rebuild_index=REBUILD_INDEX,
        metric_cutoffs=cutoffs,
        exclude_kinds=EXCLUDE_KINDS,
        raw_query_limit=RAW_QUERY_LIMIT,
    )
    report = runner.run(root / Path(BENCHMARK).expanduser(), output.parent, report_name=output.name)
    print(f"CodeGraph evaluation report: {report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
