"""Edit the paths below to diagnose saved CodeSense scripts locally."""

import sys
from pathlib import Path

REPORT = "outputs/locbench/codesense-evaluation-qwen37-raw-1211-no_rerank.json"
BENCHMARK = "outputs/locbench/locbench_v1_benchmark_raw.jsonl"
INDEXES_DIR = "evaluation/projects/.indexes"
PROJECTS_DIR = "evaluation/projects"
ROUTES = ("codegen", "ultra-codegen")
COHORT_REPORTS = (
    "evaluation/claude/outputs/claude-evaluation-locbench_raw-qwen37-turn50-1211.json",
    "evaluation/codegraph/outputs/codegraph-evaluation-locbench-raw.json",
)
OUTPUT = "outputs/locbench/oracle-funnel-qwen37-1211.json"
FROZEN_POOL_OUTPUT = "outputs/locbench/frozen-s6-pool-qwen37-1211.json"  # Empty to disable
REQUIRE_PARITY = True
SPOTLIGHT_INSTANCE_IDS = (
    "modin-project__modin-3404",
    "kiasambrook__tfl-live-tracker-7",
    "nautobot__nautobot-6837",
    "zulip__zulip-31168",
    "UXARRAY__uxarray-1117",
    "Project-MONAI__MONAI-8123",
)


def main():
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    from evaluation.oracle_funnel import analyze_oracle_funnel, common_cohort, print_funnel

    cohort = (
        common_cohort([root / p for p in (REPORT, *COHORT_REPORTS)], root / BENCHMARK)
        if COHORT_REPORTS and BENCHMARK
        else ()
    )
    result = analyze_oracle_funnel(
        report_path=root / REPORT,
        benchmark_path=root / BENCHMARK if BENCHMARK else None,
        indexes_dir=root / INDEXES_DIR,
        projects_dir=root / PROJECTS_DIR if PROJECTS_DIR else None,
        routes=ROUTES,
        cohort_query_ids=cohort,
        output_path=root / OUTPUT,
        frozen_pool_output_path=root / FROZEN_POOL_OUTPUT if FROZEN_POOL_OUTPUT else None,
        require_parity=REQUIRE_PARITY,
    )
    print_funnel(result, SPOTLIGHT_INSTANCE_IDS)
    return int(REQUIRE_PARITY and not result["parity_passed"])


if __name__ == "__main__":
    raise SystemExit(main())
