"""Read-only attribution of gold locations across the generated script and ranking stages."""

from __future__ import annotations

import inspect
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from functools import wraps
from pathlib import Path
from statistics import fmean

from codesense.ql.frag import Frag
from codesense.ql.operators import rank_score
from codesense.search import CODEGEN_ROUTES, _ranking_options
from codesense.source.snippets import SnippetReader
from evaluation.benchmark_slices import (
    classify_benchmark_slices,
    completed_ids,
    index_rows,
    load_benchmark_records,
    verify_case_matches_benchmark,
)
from evaluation.rescore import write_json
from evaluation.retrieval_metrics import _hit_callable_name, _hit_file, _location_metrics
from evaluation.script_replay import (
    _execution_route,
    _finish,
    _report,
    _run_saved_script,
    _targets,
    _understanding_target_hint,
    load_replay_context,
)

OBSERVED_OPERATORS = frozenset(
    {"match", "eval_unit", "project", "reach", "hop", "only", "boost", "cohere", "top"}
)


@dataclass(frozen=True, slots=True)
class OperatorCallSummary:
    operator: str
    call_index: int
    candidate_count: int
    unique_file_count: int
    matched_gold_files: tuple[str, ...]
    matched_gold_functions: tuple[str, ...]
    gold_best_ranks: dict[str, int]
    limit_arg: int | None = None
    boost_inputs: dict | None = None
    cohere_rank_changes: dict | None = None
    top_input: dict | None = None


class ScriptObserver:
    """Keep small intersections, not a copy of the graph for every operation."""

    def __init__(self, ctx, gold_files, gold_functions, *, target=None):
        self.gold_files = gold_files
        self.gold_functions = gold_functions
        self.options = _ranking_options(ctx, target)
        self.calls = []
        self._counts = Counter()
        self._ids = set()
        self._files = set()
        self._gold_files = set()
        self._gold_functions = set()
        self._tops = []

    @property
    def has_top_call(self):
        return bool(self._tops)

    def observed(self):
        return dict(
            candidate_count=len(self._ids),
            unique_file_count=len(self._files),
            matched_gold_files=tuple(sorted(self._gold_files)),
            matched_gold_functions=tuple(sorted(self._gold_functions)),
        )

    def summarize(self, items, *, observe=False, by=None):
        """Keep raw symbol ranks, collapsing only repeated scoring identities."""
        if isinstance(items, Frag):
            ordered = sorted(
                items.nodes, key=lambda sid: (-rank_score(items, sid, by=by, **self.options), sid)
            )
            items = map(items.nodes.__getitem__, ordered)
        ids, files, found, functions = set(), set(), set(), set()
        ranks = {}
        for element in items:
            if element.symbol_id in ids:
                continue
            ids.add(element.symbol_id)
            file = _hit_file(element)
            files.add(file)
            if file in self.gold_files:
                found.add(file)
                ranks.setdefault(file, len(ids))
                fn = f"{file}:{_hit_callable_name(element, file=file)}"
                if fn in self.gold_functions:
                    functions.add(fn)
                    ranks.setdefault(fn, len(ids))
        if observe:
            self._ids.update(ids)
            self._files.update(files)
            self._gold_files.update(found)
            self._gold_functions.update(functions)
        return dict(
            candidate_count=len(ids),
            unique_file_count=len(files),
            matched_gold_files=tuple(sorted(found)),
            matched_gold_functions=tuple(sorted(functions)),
            gold_best_ranks=ranks,
        )

    def pre_top(self, answer):
        for output, summary in reversed(self._tops):
            if output is answer:
                return summary
        return self._tops[-1][1] if self._tops else self.summarize(answer)

    def wrap_namespace(self, namespace):
        return {
            k: self._observe(k, op) if k in OBSERVED_OPERATORS else op
            for k, op in namespace.items()
        }

    def _observe(self, name, op):
        @wraps(op)
        def wrapper(*args, **kwargs):
            result = op(*args, **kwargs)
            if not isinstance(result, Frag):
                return result
            self._counts[name] += 1
            extra = {}
            summary = self.summarize(
                result, observe=True, by=kwargs.get("by") if name == "top" else None
            )
            if name in ("top", "boost", "cohere"):
                bound = inspect.signature(op).bind(*args, **kwargs).arguments
                if name == "boost":
                    extra["boost_inputs"] = {
                        k: self.summarize(bound[p], observe=True)
                        for k, p in (("primary", "base"), ("aux", "signal"))
                    }
                elif name == "cohere":
                    before = self.summarize(bound["frag"])["gold_best_ranks"]
                    after = summary["gold_best_ranks"]
                    extra["cohere_rank_changes"] = {
                        k: dict(before_rank=before[k], after_rank=v, delta=v - before[k])
                        for k, v in after.items()
                        if k in before
                    }
                else:
                    before = self.summarize(bound["frag"], by=bound.get("by"))
                    self._tops.append((result, before))
                    extra.update(
                        limit_arg=bound["n"], top_input={**before, **_changes(before, summary)}
                    )
            self.calls.append(OperatorCallSummary(name, self._counts[name], **summary, **extra))
            return result

        return wrapper


def _changes(previous, current):
    changes = {}
    for group in ("files", "functions"):
        key = "matched_gold_" + group
        old = set(previous[key])
        new = set(current[key])
        changes[f"gold_{group}_lost"] = sorted(old - new)
        changes[f"gold_{group}_added"] = sorted(new - old)
    return changes


PRIORITIES = {
    "retrieval_miss": "P2",
    "composition_loss": "Prompt/脚本组合优化",
    "pre_pool_loss": "确定性截断/扩池/cohere护栏",
    "ranking_loss": "P3-A",
}
STAGES = ("S-1", "S0", "S1", "S1b", "S2", "S3", "S4", "S5", "S6")


def classify_gold_losses(*, gold, m_s_minus_1, m_s0, m_s5, m_s6, limit):
    """Credit recoveries first, then partition the remaining misses by last reach."""
    assert m_s5 <= m_s6, "rerank pool omitted a static hit"
    assert m_s_minus_1 | m_s0 | m_s6 <= gold and len(m_s5) <= limit
    parts = dict(
        success=m_s5,
        ranking_loss=m_s6 - m_s5,
        pre_pool_loss=m_s0 - m_s6,
        composition_loss=m_s_minus_1 - (m_s0 | m_s6),
        retrieval_miss=gold - (m_s_minus_1 | m_s0 | m_s6),
    )
    counts = {k: len(v) for k, v in parts.items()}
    assert sum(counts.values()) == len(gold)
    loss = len(gold) - len(m_s5)
    return dict(
        **{k: sorted(v) for k, v in parts.items()},
        counts=counts,
        total_loss=loss,
        shares={k: counts[k] / loss for k in PRIORITIES} if loss else None,
        recovered_after_s0=sorted(m_s6 - m_s0),
        recovered_from_zero=sorted(m_s6 - m_s_minus_1),
        achievable_ranking_loss_count=max(0, min(len(m_s6), limit) - len(m_s5)),
        budget_loss_count=max(0, len(m_s6) - limit),
        irreducible_budget_overflow=max(0, len(gold) - limit),
    )


def decide_priority(loss_shares, *, threshold=0.6):
    """Only a strict majority above the threshold selects a single intervention."""
    drivers = sorted(loss_shares or {}, key=lambda k: -loss_shares[k])
    if drivers:
        drivers = drivers[: 1 if loss_shares[drivers[0]] > threshold else 2]
    return dict(drivers=drivers, actions=[PRIORITIES[k] for k in drivers])


def verify_s5_parity(original_route_result, replay_route_result):
    """Compare the persisted pre-rerank baseline without depending on transient IDs."""
    left, right = original_route_result, replay_route_result
    mismatches = []

    def compare(key, a, b, tol=None):
        if tol and isinstance(a, (float, int)) and isinstance(b, (float, int)):
            same = abs(a - b) < tol
        else:
            same = a == b
        if not same:
            mismatches.append(dict(field=key, original=a, replay=b))

    compare("actual_route", left.get("actual_route"), right.get("actual_route"))
    compare(
        "accepted_count",
        *((r.get("supplementation") or {}).get("accepted_count", 0) for r in (left, right)),
    )
    # Historical pre_rerank rows lack source labels. S5 always appends the
    # accepted lexical hits as a suffix. Never overwrite a persisted label.
    before_rerank = bool(left.get("pre_rerank"))
    added = (left.get("supplementation") or {}).get("accepted_count", 0)
    route = left.get("actual_route")
    left = left.get("pre_rerank") or left
    hits = left.get("hits", [])
    actual = right.get("hits", [])
    compare("length", len(hits), len(actual))
    for i, (a, b) in enumerate(zip(hits, actual, strict=False), 1):
        if before_rerank and "source" not in a:
            a = dict(a, source="lexical_backfill" if i > len(hits) - added else route)
        for key in ("file", "qualified_name", "kind", "line", "source", "score"):
            compare(f"hit[{i}].{key}", a.get(key), b.get(key), 1e-9 if key == "score" else None)
    for key, value in left.get("metrics", {}).items():
        if key.endswith(("_recall", "_precision", "_mrr", "_f1")) or key == "mrr":
            compare("metrics." + key, value, right.get("metrics", {}).get(key), 1e-12)
    return dict(matched=not mismatches, mismatches=mismatches)


def _freeze(bundle, ctx, reader):
    """Preserve the order and snippet bounds consumed by the online reranker."""
    view = getattr(bundle, "candidate_view", None)
    if view is not None:
        view.ensure_elements(bundle.rerank_pool_ids)
        elements = {}
    else:
        elements = ctx.symbols.get_many(bundle.rerank_pool_ids)
    for entry in bundle.rerank_pool_entries:
        e = view.element(entry.symbol_id) if view is not None else elements[entry.symbol_id]
        hit = entry.hit
        end = e.span[1] if e.span else hit.line
        yield dict(
            candidate_id=entry.candidate_id,
            symbol_id=entry.symbol_id,
            static_rank=entry.candidate_id,
            source=entry.source,
            sources=list(entry.sources) if entry.sources else [entry.source],
            file=hit.file,
            name=hit.name,
            kind=hit.kind,
            qualified_name=hit.qualified_name,
            line=hit.line,
            end_line=end,
            evidence=hit.why,
            score=hit.score,
            snippet=reader.read(hit.file, hit.line, end, signature=e.signature, doc=e.doc),
        )


def _diagnose(target, original, ctx, config, reader, pools):
    """Run the saved artifact exactly once, observing intermediates without mutation."""
    limit = config.get("search_limit", 20)
    gold = _location_metrics(
        [], target.answer, include_test_files=config.get("include_test_files", False)
    )
    groups = {
        "file": set(gold["gold_files"]),
        "function": {f"{p['file']}:{p['function']}" for p in gold["gold_functions"]},
    }
    observer = ScriptObserver(
        ctx,
        groups["file"],
        groups["function"],
        target=_understanding_target_hint(_execution_route(target), target.understanding),
    )
    answer, error = _run_saved_script(target, ctx, observer)
    replay = _finish(target, answer, ctx, config, {}, error, return_bundle=True)
    parity = verify_s5_parity(original, replay)
    row = dict(query_id=target.query_id, route=target.route, parity=parity)
    reason = replay.get("parity_unsupported_reason")
    if config.get("rerank") and not original.get("pre_rerank"):
        reason = "pre_rerank_missing"
    if reason:
        return dict(row, parity_unsupported_reason=reason)
    if replay.get("actual_route") not in CODEGEN_ROUTES or error or not answer:
        return dict(
            row,
            diagnostic=replay.get("replay_diagnostic") or "no successful script",
            parity=dict(matched=False, mismatches=parity["mismatches"] + [dict(field="script")]),
        )
    bundle = replay["deterministic_bundle"]
    stages = {"S-1": observer.observed(), "S0": observer.pre_top(answer)}
    for name, items in zip(
        STAGES[2:],
        (
            answer,
            replay["s1b_frag"],
            bundle.enforced_frag,
            bundle.expanded.frag if bundle.expanded else bundle.enforced_frag,
            bundle.static_hits,
            bundle.final_hits,
            [e.hit for e in bundle.rerank_pool_entries],
        ),
        strict=True,
    ):
        stages[name] = observer.summarize(items)
    losses = {}
    for dim, expected in groups.items():
        key = f"matched_gold_{dim}s"
        for stage in stages.values():
            n = len(stage[key])
            stage[dim + "_coverage"] = n / len(expected) if expected else None
            stage[dim + "_oracle_at_k"] = min(n, limit) / len(expected) if expected else None
        losses[dim] = classify_gold_losses(
            gold=expected,
            m_s_minus_1=set(stages["S-1"][key]),
            m_s0=set(stages["S0"][key]),
            m_s5=set(stages["S5"][key]),
            m_s6=set(stages["S6"][key]),
            limit=limit,
        )
    for prev, cur in zip(STAGES[:-1], STAGES[1:], strict=True):
        stages[cur].update(_changes(stages[prev], stages[cur]))
    s2_ids = set(bundle.enforced_frag.nodes)
    s3_ids = set(bundle.expanded.frag.nodes) if bundle.expanded else set(s2_ids)
    s5_ids = {h.symbol_id for h in bundle.final_hits}
    s6_ids = set(bundle.rerank_pool_ids)
    backfill_ids = (
        set(bundle.supplementation.supplemented_symbol_ids)
        if bundle.supplementation is not None
        else set()
    )
    s6_provenance = dict(
        s5_prefix_count=len(s5_ids & s6_ids),
        from_s2_tail_outside_s3_count=len(s6_ids & (s2_ids - s3_ids)),
        from_pure_expansion_count=len(s6_ids & (s3_ids - s2_ids)),
        from_backfill_count=len(s6_ids & backfill_ids),
        from_dual_source_count=sum(
            len(getattr(e, "sources", ())) > 1 for e in bundle.rerank_pool_entries
        ),
    )
    if reader:
        pools.append(
            dict(
                query_id=target.query_id,
                route=target.route,
                query=target.query,
                repo=target.repo,
                base_commit=target.base_commit,
                answer=target.answer,
                static_hit_ids=[h.symbol_id for h in bundle.final_hits],
                candidates=list(_freeze(bundle, ctx, reader)),
            )
        )
    return dict(
        row,
        stages=stages,
        losses=losses,
        s6_provenance=s6_provenance,
        has_top_call=observer.has_top_call,
        operators=[asdict(call) for call in observer.calls],
    )


def _mean(values):
    available = [v for v in values if v is not None]
    return fmean(available) if available else None


def _aggregate(rows):
    """Keep global gold shares separate from equally weighted non-perfect queries."""
    stages = {}
    for stage in STAGES:
        values = [r["stages"][stage] for r in rows]
        stages[stage] = {
            key: _mean(v[key] for v in values)
            for key in (
                "candidate_count",
                "unique_file_count",
                "file_coverage",
                "file_oracle_at_k",
                "function_coverage",
                "function_oracle_at_k",
            )
        }
        if stage != "S-1":
            for key in (
                "gold_files_lost",
                "gold_files_added",
                "gold_functions_lost",
                "gold_functions_added",
            ):
                stages[stage][key] = sum(len(v[key]) for v in values)
    losses = {}
    for dim in ("file", "function"):
        items = [r["losses"][dim] for r in rows]
        counts = {k: sum(v["counts"][k] for v in items) for k in ("success", *PRIORITIES)}
        total = sum(counts[k] for k in PRIORITIES)
        shares = [v["shares"] for v in items if v["shares"]]
        losses[dim] = dict(
            counts=counts,
            total_loss=total,
            loss_queries=len(shares),
            micro_shares={k: counts[k] / total for k in PRIORITIES} if total else None,
            macro_shares={k: fmean(v[k] for v in shares) for k in PRIORITIES} if shares else None,
            recovered_after_s0=sum(len(v["recovered_after_s0"]) for v in items),
            recovered_from_zero=sum(len(v["recovered_from_zero"]) for v in items),
            **{
                key: sum(v[key] for v in items)
                for key in (
                    "achievable_ranking_loss_count",
                    "budget_loss_count",
                    "irreducible_budget_overflow",
                )
            },
        )
    return dict(query_count=len(rows), stages=stages, losses=losses)


def _revision(key, cases, indexes_dir, projects_dir, report, routes, pools):
    """Release the context and all index-backed candidates before the next checkout."""
    _project, ctx, _ = load_replay_context(*key, indexes_dir=indexes_dir)
    reader = None
    if projects_dir:
        repo, commit = key
        root = projects_dir / (repo.replace("/", "__") + ("__" + commit if commit else ""))
        if not root.is_dir():
            raise FileNotFoundError(root)
        if (root / ".git").exists():
            from evaluation.hit_identity import PythonHitIdentityResolver

            PythonHitIdentityResolver(
                root, expected_commit=commit, source_mode="git_worktree", verify_on_init=True
            )
        reader = SnippetReader(root)
    rows = []
    for case in cases:
        for target in _targets(report, case, routes):
            original = case["evaluation"]["routes"][target.route]
            row = _diagnose(target, original, ctx, report["config"], reader, pools)
            row.update(
                instance_id=case.get("instance_id"),
                repo=target.repo,
                base_commit=target.base_commit,
            )
            rows.append(row)
    return rows


def common_cohort(paths, benchmark_path):
    """Only compare completed rows belonging to the exact same export."""
    records, _ = load_benchmark_records(benchmark_path)
    common = set(records)
    for path in paths:
        report = _report(path)
        for case in report["cases"]:
            if case["query_id"] in records:
                verify_case_matches_benchmark(case, records[case["query_id"]])
        common &= completed_ids(report)
    if not common:
        raise ValueError("empty common cohort")
    return sorted(common)


def analyze_oracle_funnel(
    *,
    report_path: Path,
    indexes_dir: Path,
    benchmark_path: Path | None = None,
    projects_dir: Path | None = None,
    routes=CODEGEN_ROUTES,
    cohort_query_ids=(),
    output_path: Path | None = None,
    frozen_pool_output_path: Path | None = None,
    require_parity=True,
):
    """Gate ranking conclusions and frozen exports on historical replay fidelity."""
    outputs = [p.resolve() for p in (output_path, frozen_pool_output_path) if p]
    if len(outputs) != len(set(outputs)) or any(
        p and p.resolve() in outputs for p in (report_path, benchmark_path)
    ):
        raise ValueError("output paths must be distinct from inputs")
    if not routes or not set(routes) <= set(CODEGEN_ROUTES) or len(set(routes)) != len(routes):
        raise ValueError("expected distinct codegen routes")
    report = _report(report_path)
    cases = index_rows(report["cases"])
    records, sha = load_benchmark_records(benchmark_path) if benchmark_path else (cases, None)
    groups = defaultdict(list)
    skipped = []
    for qid, record in records.items():
        case = cases.get(qid)
        if case is None:
            continue
        if benchmark_path:
            verify_case_matches_benchmark(case, record)
        if case["evaluation"].get("skipped"):
            skipped.append(qid)
            continue
        groups[case["repo"], case.get("base_commit") or ""].append(case)
    export = bool(frozen_pool_output_path and projects_dir)
    rows, pools = [], []
    for key, group in groups.items():
        rows.extend(
            _revision(
                key, group, indexes_dir, projects_dir if export else None, report, routes, pools
            )
        )
    supported = [r for r in rows if not r.get("parity_unsupported_reason")]
    matched = sum(r["parity"]["matched"] for r in supported)
    missing = sorted(records.keys() - cases.keys())
    passed = bool(supported) and matched == len(supported) and not missing
    valid = [
        r for r in supported if "stages" in r and (r["parity"]["matched"] or not require_parity)
    ]
    slices = classify_benchmark_slices(records)

    def aggregate(ids):
        return {
            route: _aggregate([r for r in valid if r["route"] == route and r["query_id"] in ids])
            for route in routes
        }

    summary = {name: aggregate(ids) for name, ids in slices.items()}
    cohort = set(cohort_query_ids)
    paired = {name: aggregate(ids & cohort) for name, ids in slices.items()} if cohort else {}
    decisions = {}
    if passed or not require_parity:
        for name, results in summary.items():
            decisions[name] = {
                route: {
                    dim: decide_priority(loss["micro_shares"]) for dim, loss in s["losses"].items()
                }
                for route, s in results.items()
            }
    result = dict(
        report=str(report_path),
        benchmark_sha256=sha,
        config=report["config"],
        routes=list(routes),
        parity_passed=passed,
        require_parity=require_parity,
        parity_matched=matched,
        parity_total=len(supported),
        unsupported=len(rows) - len(supported),
        missing_query_ids=missing,
        skipped_query_ids=skipped,
        excluded_query_ids=sorted(cases.keys() - records.keys()),
        cases=rows,
        slice_summary=summary,
        cohort_summary=paired,
        decisions=decisions,
        frozen_pool_written=bool(export and passed and len(supported) == len(rows)),
    )
    if result["frozen_pool_written"]:
        write_json(
            frozen_pool_output_path,
            dict(benchmark_sha256=sha, config=report["config"], pools=pools),
        )
    if output_path:
        write_json(output_path, result)
    return result


def print_funnel(result, spotlight):
    """Compact console view. Detailed sets and mismatches stay in the JSON."""
    print(
        f"S5 parity {result['parity_matched']}/{result['parity_total']}"
        f" unsupported={result['unsupported']}"
    )
    if not result["parity_passed"]:
        print("Parity failed", result["missing_query_ids"])
        for row in result["cases"]:
            if not row["parity"]["matched"]:
                print(row["query_id"], row["route"], row["parity"]["mismatches"][:2])
    for name, routes in result["slice_summary"].items():
        for route, data in routes.items():
            print(name, route, data["query_count"])
            for dim in ("file", "function"):
                print(
                    dim,
                    " ".join(
                        f"{stage}={v[dim + '_coverage']:.3f}"
                        for stage, v in data["stages"].items()
                        if v[dim + "_coverage"] is not None
                    ),
                )
                shares = data["losses"][dim]["micro_shares"] or {}
                print(
                    {k: round(v, 3) for k, v in shares.items()},
                    result["decisions"]
                    .get(name, {})
                    .get(route, {})
                    .get(dim, {})
                    .get("actions", []),
                )
    for row in result["cases"]:
        if (
            row["query_id"].removeprefix("locbench:") in spotlight
            or row["instance_id"] in spotlight
        ):
            print(
                row["query_id"],
                row["route"],
                "candidates/files/functions",
                *(
                    f"{k}={s['candidate_count']}/{len(s['matched_gold_files'])}/{len(s['matched_gold_functions'])}"
                    for k, s in row.get("stages", {}).items()
                ),
            )
