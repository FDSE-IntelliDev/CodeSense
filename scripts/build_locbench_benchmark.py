"""手动将过滤后的 LocBench 样本导出为标准评测 JSONL（兼容 CodeSense 与 Claude）。"""

from __future__ import annotations

import json
import sys
from contextlib import suppress
from pathlib import Path

# 第一阶段 prepare_locbench.py 产出的 filtered 文件；本脚本只读不改它。
FILTERED_PATH = "outputs/locbench/locbench_v1_filtered.json"

# 查询文本模式："clean"（轻量去除 HTML 注释与 _No response_ 等空模板段）
# 或 "raw"（原样保留 problem_statement）。修改后默认自动写入对应文件名，互不覆盖。
ISSUE_TYPE = "clean"

# 相对路径以仓库根目录为基准；SUMMARY_OUTPUT 设为空字符串可关闭汇总 JSON。
OUTPUT = f"outputs/locbench/locbench_v1_benchmark_{ISSUE_TYPE}.jsonl"
SUMMARY_OUTPUT = f"outputs/locbench/locbench_v1_benchmark_{ISSUE_TYPE}.summary.json"

# 第二层确定性规则过滤：剔除 profiler 栈泄漏与误标为 Perf/Feat 的 [Bug Report]。
EXCLUDE_CPROFILE = True
EXCLUDE_BUG_TITLE = True
EXCLUDE_TEST_TITLE = False

# 人工审出的弱质量/高噪声黑名单；按需注释/取消注释即可增删，不影响第一阶段产物。
EXCLUDE_INSTANCE_IDS: tuple[str, ...] = (
    # 仅 156 字泛泛而谈 MongoDB 更新，缺少领域与接口锚点。
    "avantifellows__quiz-backend-84",
    # 209 字极简备忘录（"Have a hunch..."），描述过于模糊。
    "Standard-Labs__real-intent-27",
    # OSError: Too many open files 报错驱动，更偏运行排障而非语义定位。
    "rwth-i6__sisyphus-191",
    # CI UserWarning 投诉且正文直接给出 conftest.py#L227 链接。
    "Open-MSS__MSS-1967",
    # 明确声明为初步观察，关键现象在 GitHub 截图里且正文直点 evaluation.py/main.py。
    "ivadomed__ivadomed-1081",
    # 引用外部个人 Fork 扩展方案的架构讨论帖。
    "alexa-pi__AlexaPi-188",
    # base_commit (38e2e19a...) 在远端不可达，三方评测均 git checkout 失败。
    "tobymao__sqlglot-4434",
)

# 可选白名单与仓库范围控制；留空/为 0 表示不限制。
INCLUDE_INSTANCE_IDS: tuple[str, ...] = ()
EXCLUDE_REPOS: tuple[str, ...] = ()
ALLOWED_REPOS: tuple[str, ...] = ()
MAX_PER_REPO = 0

# 可选本地 checkout + AST 存在性校验；默认 False 离线秒级生成，评测时仍会实时校验文件。
GROUND_WITH_CHECKOUT = False
PROJECTS_DIR = "evaluation/projects"
PROJECT_PATHS: dict[str, str] = {}


def main() -> int:
    """Forward the manually edited parameters and print the benchmark build summary."""
    if not FILTERED_PATH or not OUTPUT:
        raise ValueError("set FILTERED_PATH and OUTPUT")
    root = Path(__file__).resolve().parents[1]
    # Promote repository root ahead of scripts/ so ``evaluation`` resolves to the package.
    with suppress(ValueError):
        sys.path.remove(str(root))
    sys.path.insert(0, str(root))
    from evaluation.trace_adapters.locbench_benchmark import (
        LocBenchBenchmarkConfig,
        build_locbench_benchmark,
    )

    output_path = root / Path(OUTPUT).expanduser()
    summary_path = root / Path(SUMMARY_OUTPUT).expanduser() if SUMMARY_OUTPUT else None
    projects_dir = str(root / Path(PROJECTS_DIR).expanduser()) if GROUND_WITH_CHECKOUT else None
    summary = build_locbench_benchmark(
        filtered_path=root / Path(FILTERED_PATH).expanduser(),
        output_path=output_path,
        summary_output_path=summary_path,
        config=LocBenchBenchmarkConfig(
            issue_type=ISSUE_TYPE,
            exclude_cprofile=EXCLUDE_CPROFILE,
            exclude_bug_title=EXCLUDE_BUG_TITLE,
            exclude_test_title=EXCLUDE_TEST_TITLE,
            exclude_instance_ids=EXCLUDE_INSTANCE_IDS,
            include_instance_ids=INCLUDE_INSTANCE_IDS,
            exclude_repos=EXCLUDE_REPOS,
            allowed_repos=ALLOWED_REPOS,
            max_per_repo=MAX_PER_REPO,
            ground_with_checkout=GROUND_WITH_CHECKOUT,
            projects_dir=projects_dir,
            manual_project_paths=tuple(PROJECT_PATHS.items()),
        ),
    )
    compact = {
        key: summary[key]
        for key in (
            "issue_type",
            "total_input_cases",
            "kept_count",
            "dropped_count",
            "unique_repos",
            "category_counts",
            "zero_overlap_count",
            "cleaned_modified_count",
            "total_gold_files",
            "total_gold_functions",
            "drop_reasons",
        )
    }
    print(json.dumps(compact, ensure_ascii=False, indent=2))
    print(f"Benchmark: {output_path}")
    if summary_path is not None:
        print(f"Summary: {summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
