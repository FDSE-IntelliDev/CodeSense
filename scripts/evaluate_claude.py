"""Manual debugging entry for the independent Claude retrieval baseline."""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Edit only this block for a run; relative data paths are repository-relative.
# BENCHMARK = "outputs/taskflow_python/codesense-task-query-1204.jsonl"
BENCHMARK = "outputs/locbench/locbench_v1_benchmark_raw.jsonl"
BASE_URL = "https://dashscope.aliyuncs.com/apps/anthropic"
MODEL = "qwen3.7-plus"
CLAUDE_BIN = "claude"
CLAUDE_VERSION = "2.1.289"
PROJECTS_DIR = "evaluation/claude/projects"
OUTPUT = "evaluation/claude/outputs/claude-evaluation-locbench_raw-qwen37-turn50-1211.json"
QUERY_TIMEOUT = 300.0
PREPARE_TIMEOUT = 1800.0
LOCK_TIMEOUT = 30.0
MAX_TURNS = 50
SEARCH_LIMIT = 20
METRIC_CUTOFFS = (1, 5, 10, 20)
QUERY_LIMIT = 0  # 0 means all queries; use 2 for a small smoke run.
INCLUDE_TEST_FILES = False
SAVE_AGENT_TRACE = True  # Archive each query's native session JSONL outside the source snapshot.


def main() -> int:
    """Forward edited values to baseline objects without doing retrieval here."""
    if not isinstance(CLAUDE_VERSION, str) or not CLAUDE_VERSION.strip():
        raise ValueError("fill CLAUDE_VERSION with the installed exact version")
    root = Path(__file__).resolve().parents[1]
    # Direct execution must not import scripts/evaluation.py as the evaluation package.
    if str(root) in sys.path:
        sys.path.remove(str(root))
    sys.path.insert(0, str(root))
    from evaluation.claude.adapter import ClaudeAdapter
    from evaluation.claude.invocation import ClaudeInvocation
    from evaluation.claude.projects import ClaudeProjectManager, contained_path
    from evaluation.claude.runner import ClaudeRunner

    api_key = os.environ.get("CODESENSE_API_KEY", "")
    if not api_key.strip():
        raise ValueError("CODESENSE_API_KEY is required")
    data_root = contained_path(root / "evaluation/claude", root)
    invocation = ClaudeInvocation(
        executable=CLAUDE_BIN,
        model=MODEL,
        base_url=BASE_URL,
        api_key=api_key,
        max_turns=MAX_TURNS,
        runtime_root=data_root / ".runtime",
        save_agent_trace=SAVE_AGENT_TRACE,
    )
    adapter = ClaudeAdapter(
        invocation, expected_version=CLAUDE_VERSION, query_timeout=QUERY_TIMEOUT
    )
    manager = ClaudeProjectManager(
        data_root=data_root,
        projects_dir=root / Path(PROJECTS_DIR).expanduser(),
        prepare_timeout=PREPARE_TIMEOUT,
        lock_timeout=LOCK_TIMEOUT,
        include_test_files=INCLUDE_TEST_FILES,
    )
    runner = ClaudeRunner(
        adapter,
        manager,
        limit=SEARCH_LIMIT,
        query_limit=QUERY_LIMIT,
        include_test_files=INCLUDE_TEST_FILES,
        metric_cutoffs=METRIC_CUTOFFS,
    )
    report = runner.run(root / Path(BENCHMARK).expanduser(), root / Path(OUTPUT).expanduser())
    print(f"Claude evaluation report: {report}")
    return 0


# npx claude-lens-viewer \
#   --dir "evaluation/claude/outputs/raw/claude-evaluation/<本轮UUID>" \
#   --port 7777
if __name__ == "__main__":
    raise SystemExit(main())
