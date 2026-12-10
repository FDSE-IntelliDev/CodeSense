"""Mine CodeSense queries from successful coding-agent traces."""

from __future__ import annotations

import json
import os
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from functools import partial
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TextIO

# Edit this block before running. Relative paths are resolved from the repository root.
SOURCE = "taskflow"  # Choose "open-swe" or "taskflow".
DRY_RUN = False

# Open-SWE reads one trace JSONL.
OPEN_SWE_INPUT = "outputs/open_swe_traces/open_swe_java_sample.jsonl"
OPEN_SWE_OUTPUT = "outputs/open_swe_traces/codesense-task-query-sequential.jsonl"
OPEN_SWE_LIMIT = 10
OPEN_SWE_BASELINE_DIR = "evaluation/projects/open_swe_mining"

# TaskFlow reads the joined JSONL produced by prepare_taskflow_traces.py.
TASKFLOW_INPUT = "outputs/taskflow_python/trace-cases.jsonl"
TASKFLOW_MAX_ISSUES = 12
TASKFLOW_OUTPUT = "outputs/taskflow_python/codesense-task-query.jsonl"

# Prefers CODESENSE_MINING_API_KEY, falling back to CODESENSE_API_KEY / config.yml.
API_KEY_ENV = "CODESENSE_MINING_API_KEY"
# BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
MODEL = "qwen3.7-plus"
TIMEOUT = 300.0
MAX_RETRIES = 3
RETRY_BACKOFF = 1.0
SEGMENT_PROMPT_VERSION = "trace-segment-v3"
CONTEXT_PROMPT_VERSION = "trace-task-context-v1"
SEQUENTIAL_QUERY_PROMPT_VERSION = "trace-task-query-sequential-v3"
MIN_ISSUE_PROBLEM_CHARS = 80
MAX_SEGMENT_PROMPT_CHARS = 200000
MAX_PRIOR_CONTEXT_CHARS = 12000
EVIDENCE_PROMPT_VERSION = "trace-operations-v1"
MAX_TASK_CONTEXT_CHARS = 12000  # Shared budget for added between/after agent prose.
FOLLOWUP_ASSISTANT_MESSAGES = 2  # Stop earlier at the next tool action.

_ROOT = Path(__file__).resolve().parents[1]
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
from evaluation.repo_cache import resolve_pinned_repo, resolve_repo  # noqa: E402
from evaluation.task_segmentation import build_segmentation_prompt  # noqa: E402
from evaluation.trace_search import find_search_episodes, supervise_search_episodes  # noqa: E402


def main() -> int:
    """Mine final queries from the selected trace source."""
    if SOURCE not in {"open-swe", "taskflow"}:
        raise ValueError('SOURCE must be "open-swe" or "taskflow"')

    if SOURCE == "taskflow":
        from evaluation.trace_adapters.taskflow import iter_prepared_taskflow_cases

        if not TASKFLOW_INPUT:
            raise ValueError("set TASKFLOW_INPUT to a prepared TaskFlow JSONL")
        if type(TASKFLOW_MAX_ISSUES) is not int or TASKFLOW_MAX_ISSUES < 1:
            raise ValueError("TASKFLOW_MAX_ISSUES must be positive")
        input_path = _local_path(TASKFLOW_INPUT)
        if not input_path.is_file():
            raise ValueError(f"TaskFlow input does not exist: {input_path}")
        output_path = _output_path(TASKFLOW_OUTPUT, [input_path])
        cases = islice(iter_prepared_taskflow_cases(input_path), TASKFLOW_MAX_ISSUES)
        limit, resolver = 0, resolve_pinned_repo
    else:
        from evaluation.trace_adapters.open_swe_traces import iter_jsonl

        if not OPEN_SWE_INPUT:
            raise ValueError("set OPEN_SWE_INPUT to a trace JSONL")
        input_path = _local_path(OPEN_SWE_INPUT)
        if not input_path.is_file():
            raise ValueError(f"Open-SWE input does not exist: {input_path}")
        limit = OPEN_SWE_LIMIT
        resolver = partial(resolve_pinned_repo, projects_dir=_local_path(OPEN_SWE_BASELINE_DIR))
        output_path = _output_path(OPEN_SWE_OUTPUT, [input_path])
        cases = iter_jsonl(input_path)

    generator = None
    if not DRY_RUN:
        from evaluation.query_mining import OpenAIQueryGenerator

        generator = OpenAIQueryGenerator(
            _load_llm_config(), max_retries=MAX_RETRIES, retry_backoff=RETRY_BACKOFF
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    summary = _run_cases(
        cases,
        generator,
        output_path,
        limit=limit,
        prompt_version=SEQUENTIAL_QUERY_PROMPT_VERSION,
        context_prompt_version=CONTEXT_PROMPT_VERSION,
        issue_min_chars=MIN_ISSUE_PROBLEM_CHARS,
        segmentation_prompt_version=SEGMENT_PROMPT_VERSION,
        max_segmentation_prompt_chars=MAX_SEGMENT_PROMPT_CHARS,
        mode="task",
        dry_run=DRY_RUN,
        query_mode="sequential",
        pinned_resolver=resolver,
        max_prior_context_chars=MAX_PRIOR_CONTEXT_CHARS,
        evidence_prompt_version=EVIDENCE_PROMPT_VERSION,
        max_task_context_chars=MAX_TASK_CONTEXT_CHARS,
        followup_assistant_messages=FOLLOWUP_ASSISTANT_MESSAGES,
    )
    print(json.dumps(summary, ensure_ascii=False))
    return 0


def _load_llm_config() -> object:
    """Load mining LLM config, preferring the mining-specific API key env var."""
    from codesense.llm import LlmConfig

    api_key = os.environ.get(API_KEY_ENV, "").strip() or None
    return LlmConfig.load(
        api_key=api_key,
        base_url=BASE_URL,
        model=MODEL,
        timeout=TIMEOUT,
    )


def _local_path(path: str) -> Path:
    return _ROOT / Path(path).expanduser()


def _output_path(path: str, inputs: Iterable[Path]) -> Path:
    if not path:
        raise ValueError("set the output path for the selected source")
    output = _local_path(path)
    if output.resolve() in {source.resolve() for source in inputs}:
        raise ValueError("mining output must differ from the trace inputs")
    return output


@contextmanager
def _staged_output(path: Path) -> Iterator[TextIO]:
    """Publish query rows only after mining finishes successfully."""
    with TemporaryDirectory(dir=path.parent, prefix=".trace-queries-") as directory:
        staged = Path(directory) / path.name
        with staged.open("w", encoding="utf-8") as stream:
            yield stream
        staged.replace(path)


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
    search_count = len(find_search_episodes(case.events, case=case).episodes)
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
    query_mode: str = "retrospective",
    pinned_resolver: Callable[[str, str], Path] | None = None,
    max_prior_context_chars: int = MAX_PRIOR_CONTEXT_CHARS,
    evidence_prompt_version: str = EVIDENCE_PROMPT_VERSION,
    max_task_context_chars: int = MAX_TASK_CONTEXT_CHARS,
    followup_assistant_messages: int = FOLLOWUP_ASSISTANT_MESSAGES,
    context_prompt_version: str = CONTEXT_PROMPT_VERSION,
    issue_min_chars: int = MIN_ISSUE_PROBLEM_CHARS,
) -> dict[str, object]:
    processed = written = search_episodes = eligible_episodes = 0
    repo_states: dict[tuple[str, str, str], tuple[Path | None, FunctionGrounder | None]] = {}
    skip_reasons: Counter[str] = Counter()
    model_calls: Counter[str] = Counter()
    evidence_stats: Counter[str] = Counter()
    outcomes = []
    audit_traces = pinned_resolver is not None or query_mode == "sequential"
    with _staged_output(output_path) as output:
        for case in cases:
            if limit and written >= limit:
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
                repo_root, grounder = _grounding_for_case(
                    case, repo_states, skip_reasons, resolver=pinned_resolver
                )
                if pinned_resolver is not None and grounder is None:
                    skip_reasons["missing_verified_baseline"] += 1
                    outcomes.append(
                        {
                            "instance_id": case.instance_id,
                            "repo": case.repo,
                            "base_commit": case.base_commit,
                            "trajectory_id": case.trajectory_id,
                            "skipped": ["missing_verified_baseline"],
                        }
                    )
                    processed += 1
                    continue
                if mode == "task":
                    batch = mine_task_queries(
                        case,
                        generator,
                        segmentation_prompt_version=segmentation_prompt_version,
                        query_prompt_version=prompt_version,
                        max_segmentation_prompt_chars=max_segmentation_prompt_chars,
                        grounder=grounder,
                        strict_functions=True,
                        query_mode=query_mode,
                        max_prior_context_chars=max_prior_context_chars,
                        evidence_prompt_version=evidence_prompt_version,
                        max_task_context_chars=max_task_context_chars,
                        followup_assistant_messages=followup_assistant_messages,
                        context_prompt_version=context_prompt_version,
                        issue_min_chars=issue_min_chars,
                    )
                else:
                    batch = mine_queries(
                        case,
                        generator,
                        prompt_version=prompt_version,
                        grounder=grounder,
                        strict_functions=True,
                    )
                rows = _clean_rows(
                    [query.to_dict() for query in batch.queries],
                    repo_root,
                    language=getattr(case, "language", "java"),
                )
                search_count = batch.search_episode_count
                eligible_count = batch.eligible_episode_count
                reasons = batch.skip_reasons
            for row in rows:
                output.write(json.dumps(row, ensure_ascii=False) + "\n")
            if audit_traces:
                outcome = {
                    "instance_id": case.instance_id,
                    "repo": case.repo,
                    "base_commit": case.base_commit,
                    "trajectory_id": case.trajectory_id,
                    "search_episodes": search_count,
                    "eligible_tasks": eligible_count,
                    "skipped": list(reasons),
                }
                if not dry_run:
                    outcome["segment_event_ids"] = batch.segment_event_ids
                    outcome["fallback_attempts"] = batch.fallback_attempts
                    outcome["fallback_successes"] = batch.fallback_successes
                    if query_mode == "sequential":
                        parsed_stats = batch.evidence_stats or {}
                        calls = {
                            "segmentation": batch.segmentation_calls,
                            "compound_result_extraction": batch.compound_result_calls,
                            "usage_extraction": max(
                                0, parsed_stats.get("llm_calls", 0) - batch.compound_result_calls
                            ),
                            "answer_fallback": int(bool(batch.fallback_attempts)),
                            "query_and_context": batch.sequential_calls,
                            # The following four counters break down the aggregate
                            # above; do not add them again to the total request count.
                            "stage1_context": batch.stage1_calls,
                            "stage2_query": batch.stage2_calls,
                            "goal_focus_rewrite": batch.goal_focus_rewrite_calls,
                            "query_rewrite": batch.query_rewrite_calls,
                        }
                        model_calls.update(calls)
                        outcome["model_calls"] = calls
                        outcome["compound_result_successes"] = batch.compound_result_successes
                        outcome["dropped_prior_context"] = batch.dropped_prior_context
                        outcome["query_attempts"] = batch.sequential_attempts
                        outcome["evidence_stats"] = parsed_stats
                        outcome["task_diagnostics"] = batch.task_diagnostics
                        outcome["episode_diagnostics"] = batch.episode_diagnostics
                        evidence_stats.update(parsed_stats)
                        outcome["written_queries"] = len(rows)
                outcomes.append(outcome)
                output.flush()
                print(json.dumps(outcome, ensure_ascii=False), file=sys.stderr, flush=True)
            skip_reasons.update(reasons)
            processed += 1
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
    if audit_traces:
        summary["traces"] = outcomes
    if query_mode == "sequential":
        summary["model_calls"] = dict(model_calls)
        summary["evidence_stats"] = dict(evidence_stats)
    return summary


def _grounding_for_case(
    case: TraceCase,
    repo_states: dict[tuple[str, str, str], tuple[Path | None, FunctionGrounder | None]],
    skip_reasons: Counter[str],
    *,
    resolver: Callable[[str, str], Path] | None = None,
) -> tuple[Path | None, FunctionGrounder | None]:
    """Resolve and cache one pinned repository before query supervision."""
    repo = str(getattr(case, "repo", "") or "")
    commit = getattr(case, "base_commit", None)
    if not repo or not commit:
        return None, None
    language = str(getattr(case, "language", "java")).lower()
    key = repo, str(commit), language
    if key in repo_states:
        return repo_states[key]
    try:
        root = (resolver or resolve_repo)(repo, str(commit))
    except Exception as exc:  # noqa: BLE001 -- one repo must not stop mining
        skip_reasons[f"repo_resolve_failed:{type(exc).__name__}"] += 1
        state = None, None
    else:
        try:
            grounder = (
                FunctionGrounder(root)
                if language == "java"
                else FunctionGrounder(root, language=language)
            )
        except Exception as exc:  # noqa: BLE001 -- preserve the resolved revision
            skip_reasons[f"grounder_init_failed:{type(exc).__name__}"] += 1
            grounder = None
        state = root, grounder
    repo_states[key] = state
    return state


def _clean_rows(
    rows: list[dict[str, object]], repo_root: Path | None, *, language: str = "java"
) -> list[dict[str, object]]:
    """Annotate answers with the same pinned revision used for grounding."""
    if repo_root is None:
        return rows
    if language == "java":
        return [clean_record(row, repo_root) for row in rows]
    return [clean_record(row, repo_root, language=language) for row in rows]


if __name__ == "__main__":
    if len(sys.argv) != 1:
        raise SystemExit(
            "Edit the settings at the top of this script and run it without arguments."
        )
    raise SystemExit(main())
