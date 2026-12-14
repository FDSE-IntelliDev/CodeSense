"""Edit the paths below to rescore saved reports without calling a model."""

import sys
from pathlib import Path

REPORTS = (
    "outputs/locbench/codesense-evaluation-qwen37-raw-1211-no_rerank.json",
    "evaluation/claude/outputs/claude-evaluation-locbench_raw-qwen37-turn50-1211.json",
    "evaluation/codegraph/outputs/codegraph-evaluation-locbench-raw.json",
)
BENCHMARK = "outputs/locbench/locbench_v1_benchmark_raw.jsonl"
PROJECTS_DIRS = (
    "evaluation/projects",
    "evaluation/claude/projects",
    "evaluation/codegraph/.aligned_sources",
)
OUTPUT_DIR = "outputs/locbench/rescored"
FILTER_TO_BENCHMARK = True


def main():
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    from evaluation.rescore import RescoreConfig, rescore_reports_batch

    result = rescore_reports_batch(
        report_paths=[root / p for p in REPORTS],
        output_dir=root / OUTPUT_DIR,
        config=RescoreConfig(
            tuple(root / p for p in PROJECTS_DIRS),
            root / BENCHMARK if BENCHMARK else None,
            FILTER_TO_BENCHMARK,
        ),
    )
    for name, report in result["reports"].items():
        print(name, report["rescore_audit"]["metric_diff"])
        for group in ("slice_summary", "cohort_summary"):
            for key, s in report[group].items():
                for route, row in s["routes"].items():
                    print(
                        group,
                        key,
                        route,
                        row["completed"],
                        "/",
                        s["query_count"],
                        "File R",
                        row["file_recall"],
                        "Fn R",
                        row["function_recall"],
                    )


if __name__ == "__main__":
    main()
