"""Evaluate mined queries against CodeSense with manually edited parameters."""

from __future__ import annotations

import inspect
import json
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from codesense import Project
from codesense.llm import LlmConfig, validate_enable_thinking
from codesense.search import (
    CODEGEN_ROUTES,
    DEFAULT_EXPANSION_MARGIN,
    DEFAULT_PIPELINE_VERSION,
    DEFAULT_POOL_STRATEGY,
    DEFAULT_RERANK_MIN_KEEP,
    PIPELINE_VERSIONS,
    UNSET,
    resolve_candidate_budgets,
)

# Edit these values before running the evaluation. Parameters intentionally do
# not come from a CLI, matching the other manual debugging scripts.
_ROOT = Path(__file__).resolve().parents[1]
# BENCHMARK = str(_ROOT / "outputs/taskflow_python/codesense-task-query-1204.jsonl")
# BENCHMARK = str(_ROOT / "outputs/open_swe_traces/codesense-task-query.jsonl")
BENCHMARK = str(_ROOT / "outputs/locbench/locbench_v1_benchmark_raw.jsonl")
PROJECTS_DIR = str(_ROOT / "evaluation/projects")
INDEXES_DIR = f"{PROJECTS_DIR}/.indexes"
# Keep the completed first-pass report intact when retrying checkout failures.
# OUTPUT = str(
#     _ROOT / "outputs/taskflow_python/codesense-evaluation-qwen37-1209-no_thinking-rerank-2.json"
# )
OUTPUT = str(_ROOT / "outputs/locbench/codesense-evaluation-qwen37-raw-1214-codegen-thinking.json")

# This mapping wins over PROJECTS_DIR. Use it for repositories already present
# elsewhere on the machine; missing entries are cloned automatically.
PROJECT_PATHS: dict[str, str] = {}

ROUTES = ("lexical", "planned", "codegen", "ultra-codegen")
# ROUTES = ("codegen",)
# ROUTES = ("lexical", "planned")
# ROUTES = ["codegen"]
SEARCH_LIMIT = 20  # 最终返回给用户与参与评分的 Top-K 上限（不再锁死 20）
# 候选流水线版本："v2"（解耦扩展窗口与重排池并保留完整合法集合 S）或 "v1"（历史流程）
CANDIDATE_PIPELINE_VERSION = DEFAULT_PIPELINE_VERSION
# 线上重排候选池策略（默认且当前仅启用稳定基线 "A0"）
POOL_STRATEGY = DEFAULT_POOL_STRATEGY
# Stage 1 扩展窗口余量，仅控制扩展种子窗口 W = SEARCH_LIMIT + EXPANSION_MARGIN
EXPANSION_MARGIN = DEFAULT_EXPANSION_MARGIN
# Stage 2B 重排池独立绝对上限 B（要求 B >= SEARCH_LIMIT）；None 表示默认 SEARCH_LIMIT + 15
RERANK_POOL_LIMIT: int | None = None
ENABLE_CANDIDATE_EXPANSION = True  # Stage 1 零 LLM 结构扩展开关（宿主类 Roll-up + 主文件聚簇）
RERANK = True  # Stage 2B 可选 LLM 代码片段重排开关；默认关闭走 Stage 2A 受保护静态重排
# 数量保底，不保证文件覆盖；0 关闭。可独立扫描 0/5/10/20。
RERANK_MIN_KEEP = DEFAULT_RERANK_MIN_KEEP
# None 不发送字段，沿用服务端默认；True/False 显式开/关，各阶段独立消融。
BRIEF_ENABLE_THINKING: bool | None = False  # ultra-codegen 简报（含修复）
CODEGEN_ENABLE_THINKING: bool | None = False  # 脚本生成与修复
COMPILER_ENABLE_THINKING: bool | None = None  # planned 理解与修复
JUDGE_ENABLE_THINKING: bool | None = None  # 可选 intent 裁判
RERANK_ENABLE_THINKING: bool | None = False  # 代码片段重排
METRIC_CUTOFFS = (1, 5, 10, 20)  # 多 K 召回与 MRR 截断窗口（需 <= SEARCH_LIMIT）
QUERY_LIMIT = 0  # 评估题数上限，0 表示跑完当前 benchmark 全部样本
# Optional benchmark slicing. ``RUN_ONLY`` takes precedence when both modes
# are enabled; identifiers are matched against each record's ``query_id``.
RUN_ONLY = False
# These five queries failed repository cloning in the first-pass report.
QUERY_LIST: list[str] = []
START_FROM = False
START_ID = ""
INCLUDE_TEST_FILES = False
GROUNDING_STRATEGY = "lexical"
VIEWER_ENABLED = True
VIEWER_PORT = 8765

BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
MODEL = "qwen3.7-plus"
TIMEOUT = 300.0

# Keep the repository-local evaluation package importable when this file is
# launched as ``python scripts/evaluation.py``. The scripts directory holds
# evaluation.py, which would otherwise shadow the sibling ``evaluation``
# package; promote the repository root even when an IDE added it later.
with suppress(ValueError):
    sys.path.remove(str(_ROOT))
sys.path.insert(0, str(_ROOT))

from codesense.lang import adapter_versions  # noqa: E402
from evaluation.index_capabilities import (  # noqa: E402
    index_supports_languages,
    required_languages_by_key,
)
from evaluation.repo_cache import resolve_repo  # noqa: E402
from evaluation.retrieval_metrics import (  # noqa: E402
    _class_pair_dict as _class_pair_dict,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _f1 as _f1,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _function_name as _function_name,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _gold_path_problem as _gold_path_problem,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _gold_problems as _gold_problems,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _hit_file as _hit_file,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _hit_kind as _hit_kind,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _hit_name as _hit_name,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _integers as _integers,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _is_test_file as _is_test_file,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _location_metrics as _location_metrics,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _mapping as _mapping,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _mappings as _mappings,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _merge_locations as _merge_locations,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _pair_dict as _pair_dict,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _path as _path,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _primary_gold_invalid as _primary_gold_invalid,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _ratio as _ratio,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _score as _score,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _scoreable_locations as _scoreable_locations,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _sequence as _sequence,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _strings as _strings,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _unique as _unique,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    _unique_pairs as _unique_pairs,
)
from evaluation.retrieval_metrics import (  # noqa: E402
    normalise_metric_cutoffs,
    search_retrieval_stats,
)
from evaluation.retrieval_report import (  # noqa: E402
    _latency_stats as _latency_stats,
)
from evaluation.retrieval_report import (  # noqa: E402
    _mean as _mean,
)
from evaluation.retrieval_report import (  # noqa: E402
    _summarize as _summarize,
)
from evaluation.retrieval_report import (  # noqa: E402
    _trace_coverage as _trace_coverage,
)


class _Viewer(Protocol):
    """Narrow observer interface used by the evaluation loop."""

    url: str

    def publish(self, record: Mapping[str, object]) -> None: ...

    def finish(self, summary: Mapping[str, object]) -> None: ...

    def close(self) -> None: ...


def _index_fingerprint(project: Project) -> dict[str, object]:
    """Build the same index fingerprint schema used by ``load_replay_context``."""
    meta = project.index.meta
    scope = project.index.payload.get("source_scope", {})
    return {
        "commit": meta.commit,
        "format_version": meta.format_version,
        "parser_versions": meta.parser_versions,
        "built_at": meta.built_at,
        "source_scope.policy_version": scope.get("policy_version"),
        "source_scope": scope,
    }


def main() -> int:
    """Load the benchmark, prepare repositories, search, score, and save."""
    if (
        isinstance(RERANK_MIN_KEEP, bool)
        or not isinstance(RERANK_MIN_KEEP, int)
        or RERANK_MIN_KEEP < 0
    ):
        raise ValueError("RERANK_MIN_KEEP must be a non-negative integer")
    if CANDIDATE_PIPELINE_VERSION not in PIPELINE_VERSIONS:
        raise ValueError(
            f"CANDIDATE_PIPELINE_VERSION must be one of {PIPELINE_VERSIONS}, "
            f"got {CANDIDATE_PIPELINE_VERSION!r}"
        )
    if POOL_STRATEGY != DEFAULT_POOL_STRATEGY:
        raise ValueError(f"online evaluation only supports POOL_STRATEGY={DEFAULT_POOL_STRATEGY!r}")
    budgets = resolve_candidate_budgets(
        SEARCH_LIMIT,
        expansion_margin=EXPANSION_MARGIN,
        rerank_pool_limit=UNSET if RERANK_POOL_LIMIT is None else RERANK_POOL_LIMIT,
    )
    cutoffs = normalise_metric_cutoffs(METRIC_CUTOFFS, limit=budgets.limit)
    records = _read_jsonl(Path(BENCHMARK).expanduser())
    selection = {
        "run_only": RUN_ONLY,
        "query_list": list(QUERY_LIST),
        "start_from": START_FROM,
        "start_id": START_ID,
    }
    records = _select_records(
        records,
        run_only=RUN_ONLY,
        query_list=QUERY_LIST,
        start_from=START_FROM,
        start_id=START_ID,
    )
    language_requirements = required_languages_by_key(records)
    llm = _llm()
    thinking = _thinking_settings()
    budget_meta: dict[str, object] = {
        "candidate_pipeline_version": CANDIDATE_PIPELINE_VERSION,
        "pool_strategy": POOL_STRATEGY,
        "search_limit": budgets.limit,
        "expansion_margin": budgets.expansion_margin,
        "expansion_window": budgets.expansion_window,
        "rerank_pool_limit": budgets.rerank_pool_limit,
        "enable_candidate_expansion": ENABLE_CANDIDATE_EXPANSION,
    }
    viewer = _start_viewer(
        {
            "benchmark": str(Path(BENCHMARK).expanduser()),
            "routes": list(ROUTES),
            "metric_cutoffs": list(cutoffs),
            **budget_meta,
            "rerank": RERANK,
            "rerank_min_keep": RERANK_MIN_KEEP,
            "thinking": thinking,
            "query_limit": QUERY_LIMIT,
            "include_test_files": INCLUDE_TEST_FILES,
            "selection": selection,
        }
    )
    viewer_active = viewer is not None
    if viewer is not None:
        print(f"live evaluation: {viewer.url}")
    projects: dict[tuple[str, str | None], Project] = {}
    project_errors: dict[tuple[str, str | None], str] = {}
    project_roots: dict[tuple[str, str | None], Path] = {}
    index_fingerprints: dict[str, dict[str, object]] = {}
    cases: list[dict[str, object]] = []
    evaluated = 0

    try:
        for case_number, record in enumerate(records, 1):
            if QUERY_LIMIT and evaluated >= QUERY_LIMIT:
                break
            repo = str(record.get("repo") or "").strip()
            base_commit = _text_or_none(record.get("base_commit"))
            # Keyed by commit as well as repo: two revisions of one repository
            # need separate checkouts and separate indexes.
            key = (repo, base_commit)
            if key not in projects and key not in project_errors:
                try:
                    root = resolve_repo(
                        repo,
                        base_commit,
                        Path(PROJECTS_DIR).expanduser(),
                        manual_paths=PROJECT_PATHS,
                    )
                    project_roots[key] = root
                    projects[key] = _open_project(
                        repo,
                        root,
                        Path(INDEXES_DIR).expanduser(),
                        llm,
                        base_commit=base_commit,
                        required_languages=language_requirements[key],
                    )
                    fp_key = f"{repo}@{base_commit}" if base_commit else repo
                    index_fingerprints[fp_key] = _index_fingerprint(projects[key])
                except Exception as exc:  # noqa: BLE001 -- one repository must not stop the run
                    project_errors[key] = f"{type(exc).__name__}: {exc}"

            if key in projects:
                evaluation = _evaluate_query(
                    projects[key],
                    record,
                    routes=ROUTES,
                    limit=budgets.limit,
                    include_test_files=INCLUDE_TEST_FILES,
                    root=project_roots.get(key),
                    metric_cutoffs=cutoffs,
                    expansion_margin=budgets.expansion_margin,
                    rerank_pool_limit=budgets.rerank_pool_limit,
                    enable_candidate_expansion=ENABLE_CANDIDATE_EXPANSION,
                    rerank=RERANK,
                    rerank_min_keep=RERANK_MIN_KEEP,
                    candidate_pipeline_version=CANDIDATE_PIPELINE_VERSION,
                    pool_strategy=POOL_STRATEGY,
                )
            else:
                evaluation = _failed_query(
                    record, ROUTES, project_errors.get(key, "project unavailable")
                )
            case_result = {
                "query_id": record.get("query_id"),
                "repo": repo,
                "base_commit": base_commit,
                "instance_id": record.get("instance_id"),
                "trajectory_id": record.get("trajectory_id"),
                "evaluation": evaluation,
            }
            cases.append(case_result)
            if viewer_active and viewer is not None:
                viewer_active = _publish_viewer(
                    viewer,
                    {"key": str(case_number), **case_result},
                )
            evaluated += not evaluation.get("skipped", False)

            # if case_number % 5 == 0:
            #     break

        trace_coverage = _trace_coverage(
            cases,
            ROUTES,
            include_test_files=INCLUDE_TEST_FILES,
        )
        summary = _summarize(cases, ROUTES, trace_coverage=trace_coverage)
        report = {
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "benchmark": str(Path(BENCHMARK).expanduser().resolve()),
            "config": {
                "routes": list(ROUTES),
                "metric_cutoffs": list(cutoffs),
                **budget_meta,
                "rerank": RERANK,
                "rerank_min_keep": RERANK_MIN_KEEP,
                "thinking": thinking,
                "query_limit": QUERY_LIMIT,
                "selection": selection,
                "include_test_files": INCLUDE_TEST_FILES,
                "grounding_strategy": GROUNDING_STRATEGY,
                "model": MODEL,
            },
            "index_fingerprints": index_fingerprints,
            "summary": summary,
            "trace_coverage": trace_coverage,
            "cases": cases,
        }
        output = Path(OUTPUT).expanduser()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        if viewer_active and viewer is not None:
            _finish_viewer(
                viewer,
                {"routes": summary, "trace_coverage": trace_coverage},
            )
        print(f"evaluated {evaluated} queries; report: {output.resolve()}")
        if viewer_active and viewer is not None:
            _wait_for_viewer(viewer.url)
        return 0
    finally:
        if viewer is not None:
            _close_viewer(viewer)


def _start_viewer(meta: Mapping[str, object]) -> _Viewer | None:
    """Start the optional observer; a bind failure must not stop evaluation."""
    if not VIEWER_ENABLED:
        return None
    try:
        return _load_viewer_type().start(port=VIEWER_PORT, meta=meta)
    except Exception as exc:  # noqa: BLE001 -- an observer must never stop evaluation
        print(f"live evaluation unavailable: {type(exc).__name__}: {exc}")
        return None


def _load_viewer_type() -> Any:
    """Load the repository-local evaluation package when this script is run directly."""
    root = str(Path(__file__).resolve().parents[1])
    # Direct execution puts ``scripts/`` first, where this file would shadow
    # the sibling ``evaluation`` package. Promote the repository root even
    # when an IDE has already added it later in the import path.
    with suppress(ValueError):
        sys.path.remove(root)
    sys.path.insert(0, root)
    from evaluation.viewer import LiveEvaluationViewer

    return LiveEvaluationViewer


def _publish_viewer(viewer: _Viewer, record: Mapping[str, object]) -> bool:
    """Publish one completed query and disable streaming after observer failure."""
    try:
        viewer.publish(record)
        return True
    except Exception as exc:  # noqa: BLE001 -- an observer must never stop evaluation
        print(f"live evaluation disabled: {type(exc).__name__}: {exc}")
        return False


def _finish_viewer(viewer: _Viewer, summary: Mapping[str, object]) -> None:
    """Best-effort final summary publication."""
    try:
        viewer.finish(summary)
    except Exception as exc:  # noqa: BLE001 -- preserve the completed report
        print(f"live evaluation summary failed: {type(exc).__name__}: {exc}")


def _close_viewer(viewer: _Viewer) -> None:
    """Release optional viewer resources without changing evaluation outcome."""
    try:
        viewer.close()
    except Exception as exc:  # noqa: BLE001 -- preserve the evaluation outcome
        print(f"live evaluation shutdown failed: {type(exc).__name__}: {exc}")


def _wait_for_viewer(url: str) -> None:
    """Keep the in-memory result page available until the user stops it."""
    print(f"evaluation finished; viewer remains available at {url}")
    print("press Ctrl+C to exit")
    with suppress(KeyboardInterrupt):
        threading.Event().wait()


def _open_project(
    repo: str,
    root: Path,
    indexes_dir: Path,
    llm: object,
    *,
    base_commit: str | None = None,
    required_languages: tuple[str, ...] = (),
) -> Project:
    """Reuse one repository index, isolated by commit, building it on first use.

    The index directory name carries the commit so two revisions of the same
    repository never share an artifact. When the directory already exists its
    ``meta.json`` commit is checked against the expected one; a mismatch means
    the artifact predates commit isolation, so it is rebuilt rather than trusted.
    """
    name = repo.replace("/", "__")
    if base_commit:
        name = f"{name}__{base_commit}"
    index_dir = indexes_dir / name
    if (index_dir / "meta.json").is_file():
        project = Project.open(index_dir, llm=llm)
        from codesense.index import FORMAT_VERSION

        version_matches = (
            getattr(project.index.meta, "format_version", FORMAT_VERSION) == FORMAT_VERSION
        )
        commit_matches = not base_commit or project.index.meta.commit == base_commit
        capable = not required_languages or index_supports_languages(
            project.index.meta, required_languages, adapter_versions(required_languages)
        )
        if version_matches and commit_matches and capable:
            return project
    return Project.build(
        root,
        index_dir=index_dir,
        strategy=GROUNDING_STRATEGY,
        llm=llm,
        name=repo,
        commit=base_commit or "",
    )


def _evaluate_query(
    project: object,
    record: Mapping[str, object],
    *,
    routes: Sequence[str],
    limit: int,
    include_test_files: bool = False,
    root: Path | None = None,
    metric_cutoffs: Sequence[int] = (),
    expansion_margin: object = UNSET,
    rerank_pool_limit: object = UNSET,
    pool_margin: object = UNSET,
    enable_candidate_expansion: bool = ENABLE_CANDIDATE_EXPANSION,
    rerank: bool = RERANK,
    rerank_min_keep: int = RERANK_MIN_KEEP,
    candidate_pipeline_version: str = CANDIDATE_PIPELINE_VERSION,
    pool_strategy: str = POOL_STRATEGY,
) -> dict[str, object]:
    """Run one benchmark query through each route and retain inspectable hits.

    ``root`` is the checked-out repository. When given, every gold path is
    verified against it first: a glob or a path absent from this revision cannot
    be scored honestly, so a case whose *primary* gold is invalid is skipped
    rather than allowed to deflate recall. Problems on bonus gold are recorded
    for inspection but do not skip the case.
    """
    budgets = resolve_candidate_budgets(
        limit,
        expansion_margin=(
            EXPANSION_MARGIN
            if expansion_margin is UNSET and pool_margin is UNSET
            else expansion_margin
        ),
        rerank_pool_limit=(
            (UNSET if RERANK_POOL_LIMIT is None else RERANK_POOL_LIMIT)
            if rerank_pool_limit is UNSET and pool_margin is UNSET
            else rerank_pool_limit
        ),
        pool_margin=pool_margin,
    )
    cutoffs = normalise_metric_cutoffs(metric_cutoffs, limit=budgets.limit)
    query = str(record.get("query") or "").strip()
    answers = list(_mappings(record.get("answer")))
    trace_answers = list(_mappings(record.get("trace_answer")))
    candidates = list(_mappings(record.get("candidate_answers")))
    usable_answers = _scoreable_locations(
        answers,
        include_test_files=include_test_files,
    )
    base: dict[str, object] = {
        "query": query,
        "source_event_indices": list(_integers(record.get("source_event_indices"))),
        "answer": answers,
        "trace_answer": trace_answers,
        "candidate_answers": candidates,
    }
    gold_problems = _gold_problems(record, root) if root is not None else []
    if gold_problems:
        base["gold_problems"] = gold_problems
    if not usable_answers:
        return {**base, "skipped": True, "skip_reason": "no production-code gold", "routes": {}}
    if _primary_gold_invalid(usable_answers, gold_problems):
        return {**base, "skipped": True, "skip_reason": "invalid gold path", "routes": {}}

    route_results: dict[str, object] = {}
    for route in routes:
        started = time.perf_counter()
        result = None  # Do not reuse the preceding route's costs on failure.
        try:
            try:
                search_kwargs: dict[str, object] = {"route": route, "limit": budgets.limit}
                sig = inspect.signature(project.search)
                has_var_kw = any(
                    param.kind is inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values()
                )
                for key, value in (
                    ("expansion_margin", budgets.expansion_margin),
                    ("rerank_pool_limit", budgets.rerank_pool_limit),
                    ("enable_candidate_expansion", enable_candidate_expansion),
                    ("rerank", rerank),
                    ("rerank_min_keep", rerank_min_keep),
                    ("candidate_pipeline_version", candidate_pipeline_version),
                    ("pool_strategy", pool_strategy),
                    ("source_root", root),
                ):
                    parameter = sig.parameters.get(key)
                    if has_var_kw or (
                        parameter is not None
                        and parameter.kind
                        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
                    ):
                        search_kwargs[key] = value
                result = project.search(query, **search_kwargs)
            finally:
                # Measure only the online search call, not scoring or index setup.
                wall_elapsed = time.perf_counter() - started
            metrics, labels = _score(
                result.hits,
                answers,
                candidates,
                trace_answers=trace_answers,
                include_test_files=include_test_files,
                metric_cutoffs=cutoffs,
            )
            route_result = {
                "actual_route": result.route,
                # Route fidelity is a separate dimension from retrieval quality:
                # a degraded search still returns hits worth scoring, so metrics
                # are always kept and the fallback is flagged rather than thrown
                # away as an error. Only a raised exception loses the metrics.
                "route_fidelity": result.route == route,
                "target": list(getattr(result, "target", ()) or ()),
                "elapsed": result.elapsed,
                "wall_elapsed": wall_elapsed,
                "notes": list(result.notes),
                "script": str(getattr(result, "script", "") or ""),
                "metrics": metrics,
                "hits": [
                    {**_hit_dict(hit), "label": label}
                    for hit, label in zip(result.hits, labels, strict=True)
                ],
            }
            pipeline_info = getattr(result, "pipeline", None)
            if pipeline_info is not None:
                route_result["pipeline"] = dict(pipeline_info)
            understanding = getattr(result, "understanding", None)
            runtime = getattr(result, "runtime", None)
            if runtime:
                route_result["runtime"] = {**runtime, "wall_elapsed_ms": wall_elapsed * 1000}
            if understanding is not None:
                route_result["understanding"] = understanding
            pre_rerank_hits = ()
            rerank_info = getattr(result, "rerank", None)
            if rerank_info is not None:
                route_result["rerank"] = dict(rerank_info)
                pre_rerank_hits = tuple(getattr(result, "pre_rerank_hits", ()) or ())
                if pre_rerank_hits:
                    pre_metrics, pre_labels = _score(
                        pre_rerank_hits,
                        answers,
                        candidates,
                        trace_answers=trace_answers,
                        include_test_files=include_test_files,
                        metric_cutoffs=cutoffs,
                    )
                    route_result["pre_rerank"] = {
                        "hits": [
                            {**_hit_dict(hit), "label": label}
                            for hit, label in zip(pre_rerank_hits, pre_labels, strict=True)
                        ],
                        "metrics": pre_metrics,
                    }
            supplementation = getattr(result, "supplementation", None)
            if result.route in CODEGEN_ROUTES and supplementation is not None:
                primary_hits = supplementation.primary_hits
                primary_metrics, primary_labels = (
                    _score(
                        primary_hits,
                        answers,
                        candidates,
                        trace_answers=trace_answers,
                        include_test_files=include_test_files,
                        metric_cutoffs=cutoffs,
                    )
                    if supplementation.attempted or primary_hits != tuple(result.hits)
                    else (metrics, labels)
                )
                added_ids = set(supplementation.supplemented_symbol_ids)
                route_result.update(
                    retrieval_mode=result.route + ("_with_lexical_backfill" if added_ids else ""),
                    primary={
                        "hits": [
                            {**_hit_dict(hit), "label": label}
                            for hit, label in zip(primary_hits, primary_labels, strict=True)
                        ],
                        "metrics": primary_metrics,
                    },
                    supplementation={
                        "attempted": supplementation.attempted,
                        "accepted_count": len(added_ids),
                        "error": supplementation.error,
                        "relation_verified": False if supplementation.attempted else None,
                    },
                )
                # Preserve exact provenance even after reranking reorders or drops hits.
                for rows, saved_hits in (
                    (result.hits, route_result["hits"]),
                    (pre_rerank_hits, route_result.get("pre_rerank", {}).get("hits", ())),
                ):
                    for hit, saved in zip(rows, saved_hits, strict=True):
                        saved["source"] = (
                            "lexical_backfill" if hit.symbol_id in added_ids else result.route
                        )
            route_result["retrieval_stats"] = search_retrieval_stats(
                route_result, requested_limit=limit
            )
            route_results[route] = route_result
        except Exception as exc:  # noqa: BLE001 -- preserve other route results
            route_results[route] = {
                "error": f"{type(exc).__name__}: {exc}",
                "route_fidelity": False,
                "wall_elapsed": wall_elapsed,
                "hits": [],
            }
            # Search exceptions carry their tracker snapshot; post-search scoring
            # or serialization failures retain the already returned measurements.
            runtime = getattr(result, "runtime", None) or getattr(exc, "codesense_runtime", None)
            if runtime:
                route_results[route]["runtime"] = {
                    **runtime,
                    "wall_elapsed_ms": wall_elapsed * 1000,
                }
    return {**base, "skipped": False, "routes": route_results}


def _failed_query(
    record: Mapping[str, object], routes: Sequence[str], error: str
) -> dict[str, object]:
    return {
        "query": str(record.get("query") or "").strip(),
        "source_event_indices": list(_integers(record.get("source_event_indices"))),
        "answer": list(_mappings(record.get("answer"))),
        "trace_answer": list(_mappings(record.get("trace_answer"))),
        "candidate_answers": list(_mappings(record.get("candidate_answers"))),
        "skipped": False,
        "routes": {
            route: {"error": error, "route_fidelity": False, "hits": []} for route in routes
        },
    }


def _hit_dict(hit: object) -> dict[str, object]:
    return {
        "rank": getattr(hit, "rank", 0),
        "name": getattr(hit, "name", ""),
        "kind": getattr(hit, "kind", ""),
        "file": getattr(hit, "file", ""),
        "line": getattr(hit, "line", 0),
        "score": getattr(hit, "score", 0.0),
        "why": getattr(hit, "why", ""),
        "container": getattr(hit, "container", ""),
        "qualified_name": getattr(hit, "qualified_name", ""),
        "language": getattr(hit, "language", ""),
        "parse_status": getattr(hit, "parse_status", "complete"),
    }


def _thinking_settings() -> dict[str, bool | None]:
    """One entry-point mapping shared by requests, live meta and saved config."""
    values = {
        "brief": BRIEF_ENABLE_THINKING,
        "codegen": CODEGEN_ENABLE_THINKING,
        "compiler": COMPILER_ENABLE_THINKING,
        "judge": JUDGE_ENABLE_THINKING,
        "rerank": RERANK_ENABLE_THINKING,
    }
    for stage, value in values.items():
        validate_enable_thinking(value, name=f"{stage.upper()}_ENABLE_THINKING")
    return values


def _llm() -> LlmConfig | None:
    if all(route == "lexical" for route in ROUTES):
        return None
    return LlmConfig.load(
        base_url=BASE_URL,
        model=MODEL,
        timeout=TIMEOUT,
        **{f"{stage}_enable_thinking": value for stage, value in _thinking_settings().items()},
    )


def _read_jsonl(path: Path) -> list[Mapping[str, object]]:
    records: list[Mapping[str, object]] = []
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            value = json.loads(line)
            if not isinstance(value, Mapping):
                raise ValueError(f"line {line_number} must contain a JSON object")
            records.append(value)
    return records


def _select_records(
    records: Sequence[Mapping[str, object]],
    *,
    run_only: bool,
    query_list: Sequence[str],
    start_from: bool,
    start_id: str,
) -> list[Mapping[str, object]]:
    """Select benchmark records by query ID before any project work starts.

    ``run_only`` has precedence over ``start_from`` so accidentally enabling
    both modes cannot broaden a deliberately narrow query list. Selection
    always preserves benchmark order, while invalid IDs fail fast instead of
    silently producing a misleading empty or partial report.
    """
    if run_only:
        requested = tuple(
            dict.fromkeys(query_id.strip() for query_id in query_list if query_id.strip())
        )
        if not requested:
            raise ValueError("RUN_ONLY requires at least one query ID in QUERY_LIST")
        available = {str(record.get("query_id") or "") for record in records}
        missing = [query_id for query_id in requested if query_id not in available]
        if missing:
            raise ValueError(f"query IDs not found in benchmark: {missing!r}")
        requested_set = set(requested)
        return [record for record in records if str(record.get("query_id") or "") in requested_set]

    if start_from:
        first_id = start_id.strip()
        if not first_id:
            raise ValueError("START_FROM requires START_ID")
        for index, record in enumerate(records):
            if str(record.get("query_id") or "") == first_id:
                return list(records[index:])
        raise ValueError(f"query ID not found in benchmark: {first_id!r}")

    return list(records)


def _text_or_none(value: object) -> str | None:
    """Normalize an optional string field, treating blank as absent."""
    return value.strip() if isinstance(value, str) and value.strip() else None


if __name__ == "__main__":
    raise SystemExit(main())
