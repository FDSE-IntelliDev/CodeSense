"""Offline codegen artifacts: guarded batch replay and native IDE debug exports.

No code here builds indexes, fetches repositories, or requests a model. Native
debug files are for trusted reports: their visible Python body deliberately
does not install tracing hooks that would interfere with an IDE debugger.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import textwrap
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from codesense import Project
from codesense.ql.context import EvalContext
from codesense.ql.frag import Frag
from codesense.ql.judge import NullJudge
from codesense.ql.operators import top
from codesense.ql.script import ScriptError, normalize_script_contracts, run_script, validate_script
from codesense.search import (
    CODEGEN_ROUTES,
    _backfill_codegen,
    _enforce_target,
    _lexical,
    _namespace,
    _query_target,
    _rank,
    _ranking_options,
    _returned_target,
    normalise_target,
)
from evaluation.retrieval_metrics import _score, normalise_metric_cutoffs, retrieval_stats
from evaluation.retrieval_report import summarize, trace_coverage


@dataclass(frozen=True)
class ReplayTarget:
    """An immutable saved artifact; original identity never follows replay fallback."""

    query_id: str
    repo: str
    base_commit: str
    query: str
    route: str
    actual_route: str
    route_fidelity: bool
    script: str
    understanding: Mapping[str, object] | None
    answer: Sequence[Mapping[str, object]]
    trace_answers: Sequence[Mapping[str, object]]
    candidate_answers: Sequence[Mapping[str, object]]
    original_metrics: Mapping[str, object]
    notes: Sequence[str]
    original_error: str | None = None


def load_replay_context(
    repo: str,
    base_commit: str,
    *,
    indexes_dir: Path,
    projects_dir: Path | None = None,
) -> tuple[Project, EvalContext, dict[str, object]]:
    """Open only the exact local cache, rejecting path escapes and revision drift."""
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or (
        base_commit and not re.fullmatch(r"[0-9a-fA-F]{40}", base_commit)
    ):
        raise ValueError("expected owner/repo and a full commit hash")
    name = repo.replace("/", "__") + ("__" + base_commit if base_commit else "")
    project = Project.open(Path(indexes_dir).expanduser() / name, llm=None)
    meta = project.index.meta
    if base_commit and meta.commit != base_commit:
        raise ValueError(f"cached index commit mismatch: expected {base_commit}, got {meta.commit}")
    scope = project.index.payload.get("source_scope", {})
    ctx = replace(project.context, judge=NullJudge())
    fingerprint = {
        "commit": meta.commit,
        "format_version": meta.format_version,
        "parser_versions": meta.parser_versions,
        "built_at": meta.built_at,
        "source_scope.policy_version": scope.get("policy_version"),
        "source_scope": scope,
    }
    if projects_dir is not None:
        # Optional metadata only: never clone or check out a managed repository.
        fingerprint["repository_present"] = (Path(projects_dir).expanduser() / name).is_dir()
    return project, ctx, fingerprint


def _scored(hits, answer, trace_answers, candidates, include_tests, cutoffs):
    """Retain saved hit order and use the same scoring function as evaluation."""
    metrics, labels = _score(
        hits,
        answer,
        candidates,
        trace_answers=trace_answers,
        include_test_files=include_tests,
        metric_cutoffs=cutoffs,
    )
    return {
        "hits": [{**asdict(hit), "label": label} for hit, label in zip(hits, labels, strict=True)],
        "metrics": metrics,
    }


def _validate_context_overrides(
    context_overrides: Mapping[str, object] | None,
) -> dict[str, object]:
    """Validate the same bounded, IO-free controls for replay and native export."""
    values = dict(context_overrides or {})
    switches = {
        "normalize_identifier_affixes",
        "subtoken_fallback",
        "dedup_cross_unit_terms",
        "dedup_within_unit_terms",
    }
    weights = {
        "normalized_identifier_weight",
        "subtoken_weight",
        "subtoken_cap",
        "cohere_boost",
        "low_priority_kind_weight",
        "project_backward_decay",
        "project_hub_fanout_pivot",
    }
    if set(values) - (switches | weights):
        raise ValueError("context overrides may only change term-resolution or ranking controls")
    for name, value in values.items():
        if name in switches:
            valid = isinstance(value, bool)
        else:
            valid = (
                not isinstance(value, bool)
                and isinstance(value, (int, float))
                and math.isfinite(value)
                and value >= 0
                and (name != "low_priority_kind_weight" or value <= 1)
                and (name != "project_backward_decay" or 0 < value <= 1)
            )
        if not valid:
            raise ValueError(f"invalid context override {name}")
    return values


def _understanding_target_hint(
    route: str, understanding: Mapping[str, object] | None
) -> tuple[str, ...] | None:
    """Prefer a saved runtime contract (even []), retaining legacy report support."""
    if route == "ultra-codegen" and isinstance(understanding, Mapping):
        if isinstance(understanding.get("effective_targets"), list):
            return normalise_target(understanding["effective_targets"])
        if (
            isinstance(understood := understanding.get("result"), Mapping)
            and "targets" in understood
        ):
            return normalise_target(understood["targets"])
    return None


def _execution_route(target: ReplayTarget) -> str:
    """A failed optional understanding stage produced an ordinary codegen artifact."""
    failed = target.understanding and target.understanding.get("status") == "failed"
    if target.route == "ultra-codegen" and (target.actual_route == "codegen" or failed):
        return "codegen"
    return target.route


def finalize_replay(
    answer: Frag | None,
    ctx: EvalContext,
    *,
    query: str,
    route: str,
    understanding: Mapping[str, object] | None,
    limit: int,
    answer_gold: Sequence[Mapping[str, object]],
    trace_answers: Sequence[Mapping[str, object]] = (),
    candidate_answers: Sequence[Mapping[str, object]] = (),
    cutoffs: Sequence[int] | None = None,
    include_test_files: bool = False,
    script_error: Exception | None = None,
) -> dict[str, object]:
    """Apply target/ranking/backfill, or lexical fallback, without any LLM repair."""
    if route not in CODEGEN_ROUTES:
        raise ValueError("replay supports codegen and ultra-codegen only")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= 20:
        raise ValueError("replay limit must be an integer from 1 to 20")
    cutoffs = normalise_metric_cutoffs(
        tuple(k for k in (1, 5, 10, 20) if k <= limit) if cutoffs is None else cutoffs,
        limit=limit,
    )
    # A saved runtime contract is authoritative, even []; raw model targets
    # remain the fallback for historical reports predating online correction.
    hint = _understanding_target_hint(route, understanding)
    notes: list[str] = []
    actual_route = route
    if script_error is None and (not isinstance(answer, Frag) or not answer):
        script_error = ScriptError("generated script returned an empty or non-Frag answer")
    if script_error is not None:
        actual_route = "lexical"
        frag, _, notes, target = _lexical(query, ctx, "", (), None, hint, False, False, limit, None)
        notes.insert(0, f"fixed script failed ({script_error}); fell back to lexical")
    else:
        target = hint if hint is not None else _returned_target(answer)
        target = target if target is not None else _query_target(query)
        frag = top(answer, 20, **_ranking_options(ctx, target))
    frag = _enforce_target(frag, ctx, target)
    primary_hits = _rank(frag, limit, ctx=ctx, target=target)
    hits = primary_hits
    supplementation = None
    if actual_route in CODEGEN_ROUTES:
        hits, supplementation, extra_notes = _backfill_codegen(
            primary_hits,
            query,
            ctx,
            project="",
            vocabulary=(),
            target=target,
            limit=limit,
            judge=False,
            progress=None,
        )
        notes.extend(extra_notes)
    final = _scored(
        hits, answer_gold, trace_answers, candidate_answers, include_test_files, cutoffs
    )
    result = {
        **final,
        "final": final,
        "actual_route": actual_route,
        "route_fidelity": route == actual_route,
        "target": target,
        "notes": notes,
        "replay_diagnostic": str(script_error) if script_error is not None else None,
        "script_error_kind": getattr(script_error, "kind", None),
        "understanding": understanding,
    }
    if supplementation is not None:
        result["primary"] = _scored(
            primary_hits, answer_gold, trace_answers, candidate_answers, include_test_files, cutoffs
        )
        added = set(supplementation.supplemented_symbol_ids)
        for hit, saved in zip(hits, final["hits"], strict=True):
            saved["source"] = "lexical_backfill" if hit.symbol_id in added else actual_route
        result["supplementation"] = {
            "attempted": supplementation.attempted,
            "accepted_count": len(added),
            "supplemented_symbol_ids": list(added),
            "error": supplementation.error,
            "relation_verified": False if supplementation.attempted else None,
        }
        result["retrieval_mode"] = actual_route + ("_with_lexical_backfill" if added else "")
    result["retrieval_stats"] = retrieval_stats(
        hits,
        requested_limit=limit,
        primary_count=len(primary_hits) if supplementation is not None else None,
    )
    return result


def _targets(report: Mapping[str, object], case: Mapping[str, object], routes):
    """Decode artifacts without interpreting the original result as script output."""
    evaluation = case["evaluation"]
    for route in routes:
        if route not in evaluation.get("routes", {}):
            raise ValueError(f"query {case['query_id']} has no {route} artifact")
        result = evaluation["routes"][route]
        yield ReplayTarget(
            str(case["query_id"]),
            str(case["repo"]),
            str(case.get("base_commit") or ""),
            evaluation["query"],
            route,
            result.get("actual_route", ""),
            bool(result.get("route_fidelity")),
            str(result.get("script") or ""),
            result.get("understanding"),
            evaluation.get("answer", ()),
            evaluation.get("trace_answer", ()),
            evaluation.get("candidate_answers", ()),
            result.get("metrics", {}),
            result.get("notes", ()),
            result.get("error"),
        )


def _report(path: Path) -> dict:
    """Require unambiguous query identities before any output is generated."""
    data = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    ids = [case.get("query_id") for case in data["cases"]]
    if any(not isinstance(key, str) or not key for key in ids) or len(set(ids)) != len(ids):
        raise ValueError("report requires unique, nonempty query_id values")
    return data


def _finish(target, answer, ctx, config, fingerprint, error=None):
    """One completion path shared by batch runs and native debugger exports."""
    if not target.script.strip():
        return _unavailable(target, "no saved script: cannot replay an unavailable artifact")
    if error is not None and not isinstance(error, ScriptError):
        error = ScriptError(f"execution failed: {type(error).__name__}: {error}")
    # An ordinary script generated after understanding failure cannot replay
    # the missing semantic stage or become a faithful ultra-codegen success.
    execution_route = _execution_route(target)
    limit = config.get("search_limit", 20)
    result = finalize_replay(
        answer,
        ctx,
        query=target.query,
        route=execution_route,
        understanding=target.understanding,
        limit=limit,
        answer_gold=target.answer,
        trace_answers=target.trace_answers,
        candidate_answers=target.candidate_answers,
        cutoffs=config.get("metric_cutoffs", ()),
        include_test_files=config.get("include_test_files", False),
        script_error=error,
    )
    result.update(
        original_actual_route=target.actual_route,
        original_route_fidelity=target.route_fidelity,
        artifact_kind="successful_script"
        if target.actual_route in CODEGEN_ROUTES
        else "historical_failed_script",
        original_metrics=target.original_metrics,
        original_notes=list(target.notes),
        original_error=target.original_error,
        requested_route=target.route,
        route_fidelity=target.route == result["actual_route"],
        index_fingerprint=fingerprint,
        script=target.script,
        metric_delta={
            key: value - target.original_metrics[key]
            for key, value in result["metrics"].items()
            if isinstance(value, (int, float))
            and isinstance(target.original_metrics.get(key), (int, float))
        },
    )
    return result


def _unavailable(target: ReplayTarget, diagnostic: str) -> dict[str, object]:
    """Keep infrastructure/missing-artifact failures out of retrieval averages."""
    return {
        "error": diagnostic,
        "replay_diagnostic": diagnostic,
        "artifact_kind": "unavailable_script"
        if not target.script.strip()
        else "context_unavailable",
        "hits": [],
        "script": target.script,
        "requested_route": target.route,
        "original_actual_route": target.actual_route,
        "original_route_fidelity": target.route_fidelity,
        "original_error": target.original_error,
        "original_notes": list(target.notes),
    }


def _replay_group(key, entries, *, indexes_dir, config, context_overrides):
    """Load one revision; release its project, context and namespaces on return.

    Output slots retain original report order even when revisions are interleaved.
    """
    pending = []
    for output, targets in entries:
        for target in targets:
            if target.script.strip():
                pending.append((output, target))
            else:
                output[target.route] = _unavailable(target, "no saved script: artifact unavailable")
    if not pending:
        return
    try:
        _project, ctx, fingerprint = load_replay_context(*key, indexes_dir=indexes_dir)
    except (OSError, ValueError) as exc:
        for output, target in pending:
            output[target.route] = _unavailable(target, f"{type(exc).__name__}: {exc}")
        return
    if context_overrides:
        ctx = replace(ctx, **context_overrides, judge=NullJudge())
    for output, target in pending:
        started = time.perf_counter()
        answer, error = None, None
        try:
            source = normalize_script_contracts(target.script)
            namespace = _namespace(
                ctx,
                judge=False,
                target=_understanding_target_hint(_execution_route(target), target.understanding),
            )
            validate_script(source, namespace)
            answer = run_script(source, namespace)
        except ScriptError as exc:
            error = exc
        result = _finish(target, answer, ctx, config, fingerprint, error)
        result["elapsed"] = time.perf_counter() - started
        result["elapsed_scope"] = "fixed_script_execution_and_completion_no_llm"
        output[target.route] = result


def replay_evaluation(
    eval_json: Path,
    *,
    indexes_dir: Path,
    routes: Sequence[str] = CODEGEN_ROUTES,
    context_overrides: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Run fixed artifacts, preserving original cohorts and current fallback separately."""
    if not routes or any(route not in CODEGEN_ROUTES for route in routes):
        raise ValueError("replay supports codegen and ultra-codegen only")
    context_overrides = _validate_context_overrides(context_overrides)
    report = _report(eval_json)
    groups = {}
    cases = []
    for original in report["cases"]:
        case = {**original, "evaluation": {**original["evaluation"], "routes": {}}}
        if case["evaluation"].get("skipped"):
            cases.append(case)
            continue
        key = original["repo"], original.get("base_commit") or ""
        groups.setdefault(key, []).append(
            (case["evaluation"]["routes"], list(_targets(report, original, routes)))
        )
        cases.append(case)
    for key, entries in groups.items():
        _replay_group(
            key,
            entries,
            indexes_dir=indexes_dir,
            config=report["config"],
            context_overrides=context_overrides,
        )
    coverage = trace_coverage(
        cases, routes, include_test_files=report["config"].get("include_test_files", False)
    )
    summary = summarize(cases, routes, trace_coverage=coverage)
    for route in routes:
        results = [
            case["evaluation"]["routes"][route]
            for case in cases
            if route in case["evaluation"]["routes"]
        ]
        summary[route]["original_degraded"] = sum(
            bool(result.get("original_actual_route")) and result["original_actual_route"] != route
            for result in results
        )
        summary[route]["replay_failures"] = {
            kind: sum(result.get("script_error_kind") == kind for result in results)
            for kind in ("syntax", "validation", "runtime", "budget")
        }
        for kind in ("context_unavailable", "unavailable_script"):
            summary[route]["replay_failures"][kind] = sum(
                r.get("artifact_kind") == kind for r in results
            )
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "benchmark": report.get("benchmark", ""),
        "config": {
            **report["config"],
            "routes": list(routes),
            "mode": "fixed_script_replay",
            "source_report": str(eval_json),
            "context_overrides": dict(context_overrides or {}),
        },
        "cases": cases,
        "trace_coverage": coverage,
        "summary": summary,
    }


def export_debug_scripts(
    eval_json: Path,
    query_id: str,
    *,
    out_dir: Path,
    indexes_dir: Path,
    context_overrides: Mapping[str, object] | None = None,
) -> dict[str, Path]:
    """Export visible, preflight-checked Python statements, never exec(string)."""
    context_overrides = _validate_context_overrides(context_overrides)
    report = _report(eval_json)
    case = next((case for case in report["cases"] if case["query_id"] == query_id), None)
    if case is None:
        raise ValueError(f"query ID not found: {query_id}")
    # Evaluation may run either script route alone. Discover this query's
    # artifacts before loading a potentially large index or writing any files.
    available = tuple(
        route for route in CODEGEN_ROUTES if route in case["evaluation"].get("routes", {})
    )
    if not available:
        raise ValueError(f"query {query_id} has no codegen routes to export")
    _, ctx, fingerprint = load_replay_context(
        case["repo"], case.get("base_commit") or "", indexes_dir=indexes_dir
    )
    directory = Path(out_dir).expanduser()
    ctx = replace(ctx, **context_overrides, judge=NullJudge())
    targets = list(_targets(report, case, available))
    generated = {}
    for target in targets:
        source = normalize_script_contracts(target.script)
        hint = _understanding_target_hint(_execution_route(target), target.understanding)
        namespace = _namespace(ctx, judge=False, target=hint)
        preflight_error = None
        preflight_kind = None
        try:
            if not source.strip():
                raise ScriptError("no saved script", kind="validation")
            validate_script(source, namespace)
        except ScriptError as exc:
            preflight_error = str(exc)
            preflight_kind = exc.kind
        metadata = {
            "query_id": query_id,
            "repo": target.repo,
            "base_commit": target.base_commit,
            "query": target.query,
            "answer": target.answer,
            "original_metrics": target.original_metrics,
            "actual_route": target.actual_route,
            "index_fingerprint": fingerprint,
            "context_overrides": context_overrides,
        }
        header = "\n".join(
            "# " + line for line in json.dumps(metadata, ensure_ascii=False, indent=2).splitlines()
        )
        if target.actual_route == "codegen" and target.route == "ultra-codegen":
            header += "\n# Historical successful codegen script after understanding failure."
        elif target.actual_route not in CODEGEN_ROUTES:
            header += (
                "\n# Historical failed script: original hits came from fallback, not this body."
            )
        bindings = "\n".join(f"{name} = _replay_namespace[{name!r}]" for name in namespace)
        body = (
            source
            if preflight_error is None
            else "\n".join("# " + line for line in source.splitlines()) + "\npass"
        )
        # Static-invalid historical artifacts remain visible as comments rather
        # than making the entire generated file unparseable or bypassing policy.
        initial_error = (
            f"_ReplayScriptError({preflight_error!r}, kind={preflight_kind!r})"
            if preflight_error
            else "None"
        )
        prefix = (
            f"{header}\n# Preparation (offline; native IDE debug file, not a sandbox)\n"
            "import json as _replay_json\nimport sys as _replay_sys\n"
            "from pathlib import Path as _ReplayPath\n"
            f"_replay_sys.path.insert(0, {str(Path(__file__).resolve().parents[1])!r})\n"
            "from evaluation.script_replay import (\n"
            "    ReplayTarget, load_replay_context, _finish, _execution_route,\n"
            "    _understanding_target_hint,\n)\n"
            "from dataclasses import replace as _replay_replace\n"
            "from codesense.ql.judge import NullJudge as _ReplayNullJudge\n"
            "from codesense.search import _namespace\n"
            "from codesense.ql.script import ScriptError as _ReplayScriptError\n"
            f"_replay_target = ReplayTarget(**{asdict(target)!r})\n"
            "_replay_project, _replay_context, _replay_fingerprint = load_replay_context(\n"
            f"    {target.repo!r}, {target.base_commit!r},\n"
            f"    indexes_dir=_ReplayPath({str(Path(indexes_dir).resolve())!r}))\n"
            f"_replay_overrides = {context_overrides!r}\n"
            "_replay_context = _replay_replace(\n"
            "    _replay_context, **_replay_overrides, judge=_ReplayNullJudge())\n"
            "_replay_target_hint = _understanding_target_hint(\n"
            "    _execution_route(_replay_target), _replay_target.understanding)\n"
            "_replay_namespace = _namespace(\n"
            "    _replay_context, judge=False, target=_replay_target_hint)\n" + bindings + "\n"
            f"_replay_error = {initial_error}\n"
            "answer = None\n# Script body: set IDE breakpoints on these actual statements.\ntry:\n"
        )
        footer = (
            "\nexcept Exception as _replay_exc:\n    _replay_error = _replay_exc\n"
            "# Common target/ranking/backfill/scoring completion\n"
            "_replay_result = _finish(_replay_target, answer, _replay_context,\n"
            f"    {report['config']!r}, _replay_fingerprint, _replay_error)\n"
            "print(_replay_json.dumps(_replay_result, ensure_ascii=False, indent=2))\n"
        )
        generated[target.route] = prefix + textwrap.indent(body, "    ") + footer
    directory.mkdir(parents=True, exist_ok=True)
    paths = {}
    for route, source in generated.items():
        path = directory / (route.replace("-", "_") + "_replay.py")
        path.write_text(source, encoding="utf-8")
        paths[route] = path
    return paths


def replay_output_directory(eval_json: Path, query_id: str) -> Path:
    """Bound the directory component and retain uniqueness for long trace IDs."""
    slug = re.sub(r"[^a-zA-Z0-9_.-]+", "-", query_id).strip(".-")[:40] or "query"
    digest = hashlib.sha256(query_id.encode()).hexdigest()[:10]
    return Path("outputs/replay") / f"{slug}-{digest}"
