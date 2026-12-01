"""Join local TaskFlow and Pro v1 Parquet inputs for query mining."""

from __future__ import annotations

import json
import sys
from contextlib import suppress
from pathlib import Path

# Fill in the downloaded Parquet paths. Relative paths use the repository root.
TRACE_PATHS: tuple[str, ...] = ()
PROMPTS = ""
PRO_V1 = ""
TRACE_REVISION = "a5ec6ad8428715a689ee62cf7cef82334773c958"
PROMPTS_REVISION = "5d13d3f8b2bb6d44e123c4ba4962104d7d10de66"
PRO_V1_REVISION = "2d52cb3df914a3fcf80c7f66738b3a88ae37fc50"
OUTPUT = "outputs/taskflow_python/trace-cases.jsonl"


def main() -> int:
    """Forward the edited paths to the TaskFlow adapter and print the counts."""
    if not (TRACE_PATHS and PROMPTS and PRO_V1 and OUTPUT):
        raise ValueError("set TRACE_PATHS, PROMPTS, PRO_V1 and OUTPUT")
    root = Path(__file__).resolve().parents[1]
    # Resolve the evaluation package ahead of scripts/evaluation.py.
    with suppress(ValueError):
        sys.path.remove(str(root))
    sys.path.insert(0, str(root))
    from evaluation.trace_adapters.taskflow import prepare_taskflow_traces

    summary = prepare_taskflow_traces(
        [root / Path(path).expanduser() for path in TRACE_PATHS],
        prompts_path=root / Path(PROMPTS).expanduser(),
        pro_v1_path=root / Path(PRO_V1).expanduser(),
        source_revisions={
            "traces": TRACE_REVISION,
            "prompts": PROMPTS_REVISION,
            "pro_v1": PRO_V1_REVISION,
        },
        output_path=root / Path(OUTPUT).expanduser(),
    )
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
