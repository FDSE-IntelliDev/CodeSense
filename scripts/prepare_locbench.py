"""手动下载/复用 LocBench 原始数据并导出基础过滤后的原始样本。"""

from __future__ import annotations

import json
import sys
from contextlib import suppress
from pathlib import Path

# 数据来源与分页网络参数；仅当 raw 不存在或明确覆盖时联网。
DATASET = "czlll/Loc-Bench_V1"
DATASET_CONFIG = "default"
SPLIT = "test"
ENDPOINT = "https://datasets-server.huggingface.co/rows"
PAGE_SIZE = 100
TIMEOUT = 30.0
MAX_RETRIES = 3

# 相对路径以仓库根目录为基准；已有 raw 默认复用，不会覆盖重下。
RAW_PATH = "outputs/locbench/locbench_v1_raw.json"
OVERWRITE_RAW = False
OUTPUT = "outputs/locbench/locbench_v1_filtered.json"
REJECTED_OUTPUT = "outputs/locbench/locbench_v1_rejected.json"  # 空字符串关闭被拒清单。

# 类别、生产文件/函数/目录的最低数量。目录复用统一 Python 源码分类。
CATEGORIES = ("Feature Request", "Performance Issue")
MIN_PROD_FILES = 2
MIN_EDIT_FUNCTIONS = 2
MIN_PROD_DIRS = 1

# 仅对原始正文做确定性筛选，不调用模型改写。
EXCLUDE_TRACEBACK = True
EXCLUDE_PR_SUMMARY = True
MIN_PROBLEM_CHARS = 150
MAX_PROBLEM_CHARS = 2500
EXCLUDE_PASTED_TARGET_DEF = True

# 留空/为 0 时不限制仓库；设置上限后按 instance_id 稳定选取。
ALLOWED_REPOS: tuple[str, ...] = ()
MAX_PER_REPO = 0


def main() -> int:
    """Forward the manually edited parameters and display the preparation summary."""
    if not RAW_PATH or not OUTPUT:
        raise ValueError("set RAW_PATH and OUTPUT")
    root = Path(__file__).resolve().parents[1]
    # Resolve the evaluation package ahead of scripts/evaluation.py.
    with suppress(ValueError):
        sys.path.remove(str(root))
    sys.path.insert(0, str(root))
    from evaluation.trace_adapters.locbench import LocBenchFilterConfig, prepare_locbench_dataset

    output_path = root / Path(OUTPUT).expanduser()
    rejected_path = root / Path(REJECTED_OUTPUT).expanduser() if REJECTED_OUTPUT else None
    summary = prepare_locbench_dataset(
        raw_path=root / Path(RAW_PATH).expanduser(),
        output_path=output_path,
        rejected_output_path=rejected_path,
        dataset=DATASET,
        config_name=DATASET_CONFIG,
        split=SPLIT,
        endpoint=ENDPOINT,
        page_size=PAGE_SIZE,
        timeout=TIMEOUT,
        max_retries=MAX_RETRIES,
        overwrite_raw=OVERWRITE_RAW,
        filter_config=LocBenchFilterConfig(
            categories=CATEGORIES,
            min_prod_files=MIN_PROD_FILES,
            min_edit_functions=MIN_EDIT_FUNCTIONS,
            min_prod_dirs=MIN_PROD_DIRS,
            exclude_traceback=EXCLUDE_TRACEBACK,
            exclude_pr_summary=EXCLUDE_PR_SUMMARY,
            min_problem_chars=MIN_PROBLEM_CHARS,
            max_problem_chars=MAX_PROBLEM_CHARS,
            exclude_pasted_target_def=EXCLUDE_PASTED_TARGET_DEF,
            allowed_repos=ALLOWED_REPOS,
            max_per_repo=MAX_PER_REPO,
        ),
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"Filtered: {output_path}")
    if rejected_path is not None:
        print(f"Rejected: {rejected_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
