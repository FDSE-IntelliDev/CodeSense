"""Mine reviewable CodeSense queries from Open-SWE trace JSONL records."""

from __future__ import annotations

import json
import sys
from collections import Counter
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path

# Edit these values before running this script. The API key is still read from
# the CODESENSE_API_KEY environment variable by LlmConfig.
_ROOT = Path(__file__).resolve().parents[1]
INPUT = str(_ROOT / "outputs/open_swe_traces/open_swe_java_sample.jsonl")
OUTPUT_DIR = str(_ROOT / "outputs/open_swe_traces")
OUTPUT = f"{OUTPUT_DIR}/codesense-task-query.jsonl"
LIMIT = 0
DRY_RUN = False
BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
MODEL = "qwen3.7-plus"
TIMEOUT = 300.0
PROMPT_VERSION = "trace-search-v3"
SEGMENT_PROMPT_VERSION = "trace-segment-v2"
TASK_QUERY_PROMPT_VERSION = "trace-task-query-v1"
MAX_SEGMENT_PROMPT_CHARS = 200000
# Keep the repository-local evaluation package importable when this file is
# launched as ``python scripts/mine_trace_queries.py``. The scripts directory
# contains evaluation.py, so the repository root must precede it even when an
# IDE has already added the root later in sys.path.
with suppress(ValueError):
    sys.path.remove(str(_ROOT))
sys.path.insert(0, str(_ROOT))

from evaluation.answer_cleaning import clean_record  # noqa: E402
from evaluation.function_grounding import FunctionGrounder  # noqa: E402
from evaluation.models import TraceCase  # noqa: E402
from evaluation.query_mining import (  # noqa: E402
    QueryGenerator,
    build_prompt,
    mine_queries,
    mine_task_queries,
)
from evaluation.repo_cache import resolve_repo  # noqa: E402
from evaluation.task_segmentation import build_segmentation_prompt  # noqa: E402
from evaluation.trace_search import find_search_episodes, supervise_search_episodes  # noqa: E402


def main() -> int:
    if not INPUT:
        raise ValueError("set INPUT to an Open-SWE trace JSONL path")
    if not OUTPUT:
        raise ValueError("set OUTPUT to a query or prompt JSONL path")

    input_path = Path(INPUT).expanduser()
    output_path = Path(OUTPUT).expanduser()
    from codesense.llm import LlmConfig
    from evaluation.query_mining import OpenAIQueryGenerator
    from evaluation.trace_adapters.open_swe_traces import iter_jsonl

    generator = None
    if not DRY_RUN:
        generator = OpenAIQueryGenerator(
            LlmConfig.load(
                base_url=BASE_URL,
                model=MODEL,
                timeout=TIMEOUT,
            )
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    summary = _run_cases(
        iter_jsonl(input_path),
        generator,
        output_path,
        limit=LIMIT,
        prompt_version=TASK_QUERY_PROMPT_VERSION,
        segmentation_prompt_version=SEGMENT_PROMPT_VERSION,
        max_segmentation_prompt_chars=MAX_SEGMENT_PROMPT_CHARS,
        mode="task",# 改成episode则使用老版每个搜索event抽一个query
        dry_run=DRY_RUN,
    )
    print(json.dumps(summary, ensure_ascii=False))
    return 0


def _prompt_rows(
    case: TraceCase, prompt_version: str
) -> tuple[list[dict[str, object]], int, int, tuple[str, ...]]:
    supervision = supervise_search_episodes(case, strict_functions=True)
    rows = [
        {
            "type": "prompt",
            "repo": case.repo,
            "trajectory_id": case.trajectory_id,
            "anchor_event": item.episode.anchor_event,
            "source_event_indices": [event.index for event in item.episode.context_events],
            "result_event_indices": [event.index for event in item.episode.result_events],
            "prompt": build_prompt(case, item, prompt_version=prompt_version),
        }
        for item in supervision.episodes
    ]
    return (
        rows,
        supervision.search_episode_count,
        len(supervision.episodes),
        supervision.skip_reasons,
    )


def _task_prompt_rows(
    case: TraceCase, prompt_version: str, max_prompt_chars: int
) -> tuple[list[dict[str, object]], int, int, tuple[str, ...]]:
    """Dry-run previews only the first LLM call; segments do not exist yet."""
    search_count = len(find_search_episodes(case.events).episodes)
    try:
        prompt = build_segmentation_prompt(
            case, prompt_version=prompt_version, max_prompt_chars=max_prompt_chars
        )
    except ValueError as exc:
        return [], search_count, 0, (str(exc),)
    return (
        [
            {
                "type": "segmentation_prompt",
                "repo": case.repo,
                "trajectory_id": case.trajectory_id,
                "prompt": prompt,
            }
        ],
        search_count,
        0,
        (),
    )


def _run_cases(
    cases: Iterable[TraceCase],
    generator: QueryGenerator | None,
    output_path: Path,
    *,
    limit: int,
    prompt_version: str,
    dry_run: bool,
    mode: str = "episode",
    segmentation_prompt_version: str = SEGMENT_PROMPT_VERSION,
    max_segmentation_prompt_chars: int = MAX_SEGMENT_PROMPT_CHARS,
) -> dict[str, object]:
    processed = written = search_episodes = eligible_episodes = 0
    repo_states: dict[tuple[str, str], tuple[Path | None, FunctionGrounder | None]] = {}
    skip_reasons: Counter[str] = Counter()
    with output_path.open("w", encoding="utf-8") as output:
        for case in cases:
            if limit and processed >= limit:
                break
            if dry_run:
                if mode == "task":
                    rows, search_count, eligible_count, reasons = _task_prompt_rows(
                        case, segmentation_prompt_version, max_segmentation_prompt_chars
                    )
                else:
                    rows, search_count, eligible_count, reasons = _prompt_rows(case, prompt_version)
            else:
                if generator is None:
                    raise ValueError("generator is required unless DRY_RUN is true")
                repo_root, grounder = _grounding_for_case(case, repo_states, skip_reasons)
                if mode == "task":
                    batch = mine_task_queries(
                        case,
                        generator,
                        segmentation_prompt_version=segmentation_prompt_version,
                        query_prompt_version=prompt_version,
                        max_segmentation_prompt_chars=max_segmentation_prompt_chars,
                        grounder=grounder,
                        strict_functions=True,
                    )
                else:
                    batch = mine_queries(
                        case,
                        generator,
                        prompt_version=prompt_version,
                        grounder=grounder,
                        strict_functions=True,
                    )
                rows = [query.to_dict() for query in batch.queries]
                rows = _clean_rows(rows, repo_root)
                search_count = batch.search_episode_count
                eligible_count = batch.eligible_episode_count
                reasons = batch.skip_reasons
            for row in rows:
                output.write(json.dumps(row, ensure_ascii=False) + "\n")
            skip_reasons.update(reasons)
            processed += 1
            if processed % 10 == 0:
                break
            written += len(rows)
            search_episodes += search_count
            eligible_episodes += eligible_count
    summary = {
        "processed_traces": processed,
        "search_episodes": search_episodes,
        "eligible_episodes": eligible_episodes,
        "written_queries": written,
        "skipped": dict(skip_reasons),
    }
    if mode == "task":
        summary["eligible_tasks"] = eligible_episodes
        summary["written_tasks"] = 0 if dry_run else written
    return summary


def _grounding_for_case(
    case: TraceCase,
    repo_states: dict[tuple[str, str], tuple[Path | None, FunctionGrounder | None]],
    skip_reasons: Counter[str],
) -> tuple[Path | None, FunctionGrounder | None]:
    """Resolve and cache one pinned repository before query supervision."""
    repo = str(getattr(case, "repo", "") or "")
    commit = getattr(case, "base_commit", None)
    if not repo or not commit:
        return None, None
    key = repo, str(commit)
    if key in repo_states:
        return repo_states[key]
    try:
        root = resolve_repo(*key)
    except Exception as exc:  # noqa: BLE001 -- one repo must not stop mining
        skip_reasons[f"repo_resolve_failed:{type(exc).__name__}"] += 1
        state = None, None
    else:
        try:
            grounder = FunctionGrounder(root)
        except Exception as exc:  # noqa: BLE001 -- preserve the resolved revision
            skip_reasons[f"grounder_init_failed:{type(exc).__name__}"] += 1
            grounder = None
        state = root, grounder
    repo_states[key] = state
    return state


def _clean_rows(rows: list[dict[str, object]], repo_root: Path | None) -> list[dict[str, object]]:
    """Annotate answers with the same pinned revision used for grounding."""
    if repo_root is None:
        return rows
    return [clean_record(row, repo_root) for row in rows]


if __name__ == "__main__":
    raise SystemExit(main())
