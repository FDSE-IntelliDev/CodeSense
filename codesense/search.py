"""Turning a query into ranked results.

Four routes, and the choice between them is a real trade-off:

    codegen   the model writes a query script from the query and operator spec.
              Best measured recall (R@100 58% over three samples) and the only
              route that can express control flow. Costs one LLM call.
    planned   the model does NLP only -- pick terms, group them, state
              relations -- and statistics decides structure and ordering
              (R@100 51%). More deterministic, and the plan is inspectable
              before it runs.
    lexical   no model at all. The query's own words, plus whatever the
              expansion table grounds them to. Weak on its own, but it is what
              runs when there is no API key, and it is the floor everything
              else is measured against.
    ultra-codegen first extracts structured understanding, then shares the
              codegen script pipeline. Two normal LLM stages, not a new executor.

Every route returns the same `SearchResult`, and every route carries the
script or plan that produced it. **The artifact is the point**: a result you
cannot inspect or re-run with one line changed is not much use in research.
"""

from __future__ import annotations

import heapq
import inspect
import logging
import posixpath
import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial, wraps
from pathlib import Path
from typing import Any

from codesense.llm.codegen import CODEGEN_CANDIDATE_LIMIT
from codesense.llm.schema import QueryUnderstandingResult, RetrievalBrief, TargetKind
from codesense.llm.usage import track_usage, zero_token_usage
from codesense.ql.compile.spec import normalise_target
from codesense.ql.context import EvalContext
from codesense.ql.expansion import (
    ExpandedPool,
    ExpansionConfig,
    expand_candidates,
    protected_static_select,
)
from codesense.ql.frag import Element, Evidence, Frag, Verdict
from codesense.ql.judge import Judge, JudgeItem, NullJudge
from codesense.ql.operators import (
    boost,
    cohere,
    degree,
    eval_unit,
    hop,
    intent,
    low_priority_kind_multipliers,
    match,
    rank_score,
    reach,
    top,
)
from codesense.ql.operators import project as project_frag
from codesense.ql.operators import score_of as score_of
from codesense.ql.operators.select import element_kinds, only
from codesense.ql.operators.unit import _match_name, _match_terms
from codesense.ql.probe import (
    ProbeConcept,
    ProbeConfig,
    ProbeInput,
    ProbeReport,
    ProbeTerm,
    probe_brief,
)
from codesense.ql.satisfiers import AnnotationSatisfier, LexicalSatisfier, ModifierSatisfier
from codesense.ql.unit import QueryUnit, Term

__all__ = [
    "CODEGEN_ROUTES",
    "DEFAULT_EXPANSION_MARGIN",
    "DEFAULT_PIPELINE_VERSION",
    "DEFAULT_POOL_STRATEGY",
    "DEFAULT_RERANK_MIN_KEEP",
    "DEFAULT_RERANK_POOL_MARGIN",
    "PIPELINE_VERSIONS",
    "UNSET",
    "CandidateBudgets",
    "CodegenSupplementation",
    "Hit",
    "IntentFallbackPolicy",
    "ROUTES",
    "SearchResult",
    "collect_pool_suffix",
    "representative_vocabulary",
    "resolve_candidate_budgets",
    "search",
]

_log = logging.getLogger(__name__)

Progress = Callable[..., None]

CODEGEN_ROUTES = ("codegen", "ultra-codegen")
ROUTES = ("codegen", "planned", "lexical", "ultra-codegen")
# Sentinel distinguishing an omitted budget argument from an explicit default.
UNSET: Any = object()
# Stage 1 expansion window margin (W = K + expansion_margin).
DEFAULT_EXPANSION_MARGIN = 15
# Independent default margin for Stage 2B rerank pool cap (B = K + 15).
DEFAULT_RERANK_POOL_MARGIN = 15
PIPELINE_VERSIONS = ("v1", "v2")
DEFAULT_PIPELINE_VERSION = "v2"
DEFAULT_POOL_STRATEGY = "A0"
ONLINE_POOL_STRATEGIES = ("A0",)
# A caller-adjustable count floor; it does not guarantee cross-file coverage.
DEFAULT_RERANK_MIN_KEEP = 10


@dataclass(frozen=True, slots=True)
class CandidateBudgets:
    """Resolved, decoupled Stage 1 expansion window (W) and Stage 2B pool cap (B)."""

    limit: int
    expansion_margin: int
    expansion_window: int
    rerank_pool_limit: int


def _validate_non_negative_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def resolve_candidate_budgets(
    limit: int,
    *,
    expansion_margin: object = UNSET,
    rerank_pool_limit: object = UNSET,
    pool_margin: object = UNSET,
) -> CandidateBudgets:
    """Resolve K, Stage 1 W, and Stage 2B B with strict validation and legacy mapping.

    - ``pool_margin`` is accepted only as a standalone legacy alias mapping to
      ``expansion_margin = m`` and ``B = K + m``. Combining it with either new
      budget parameter raises ``ValueError``.
    - New parameters resolve defaults independently: ``expansion_margin`` never
      derives ``rerank_pool_limit``.
    - When ``limit == 0``, effective ``expansion_window`` and
      ``rerank_pool_limit`` are both 0 after validating explicit inputs.
    """
    k = _validate_non_negative_int(limit, "limit")
    if pool_margin is not UNSET:
        if expansion_margin is not UNSET or rerank_pool_limit is not UNSET:
            raise ValueError(
                "pool_margin cannot be combined with expansion_margin or rerank_pool_limit"
            )
        margin = _validate_non_negative_int(pool_margin, "pool_margin")
        if k == 0:
            return CandidateBudgets(
                limit=0, expansion_margin=margin, expansion_window=0, rerank_pool_limit=0
            )
        return CandidateBudgets(
            limit=k,
            expansion_margin=margin,
            expansion_window=k + margin,
            rerank_pool_limit=k + margin,
        )

    eff_margin = (
        DEFAULT_EXPANSION_MARGIN
        if expansion_margin is UNSET
        else _validate_non_negative_int(expansion_margin, "expansion_margin")
    )
    if rerank_pool_limit is UNSET:
        eff_pool = 0 if k == 0 else k + DEFAULT_RERANK_POOL_MARGIN
    else:
        raw_pool = _validate_non_negative_int(rerank_pool_limit, "rerank_pool_limit")
        if k > 0 and raw_pool < k:
            raise ValueError(f"rerank_pool_limit ({raw_pool}) must be >= limit ({k})")
        eff_pool = 0 if k == 0 else raw_pool
    eff_window = 0 if k == 0 else k + eff_margin
    return CandidateBudgets(
        limit=k,
        expansion_margin=eff_margin,
        expansion_window=eff_window,
        rerank_pool_limit=eff_pool,
    )


#: How much vocabulary goes into the prompt. The whole thing does not fit for a
#: large project, and the tail is mostly typos and one-off locals.
VOCAB_FOR_PROMPT = 1200

# ASCII boundaries let English file words touch Han text in mixed-language queries.
_FILE_MENTION = re.compile(r"(?a:\bfiles?\b)|文件", re.IGNORECASE)


def _guard_inferred_target(
    query: str, inferred: tuple[str, ...]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Reject only file hints lacking even a file mention; preserve other kinds."""
    if "file" in inferred and _FILE_MENTION.search(query) is None:
        return (
            tuple(kind for kind in inferred if kind != "file"),
            ("dropped ungrounded file target (query does not mention files)",),
        )
    return inferred, ()


def _resolve_understanding_target(
    query: str,
    understood: QueryUnderstandingResult | RetrievalBrief,
    record: dict[str, object],
    requested: tuple[str, ...] | None,
) -> tuple[str, ...]:
    """Audit the runtime contract without mutating the raw understanding result."""
    if requested is not None:  # An explicit empty target is also authoritative.
        effective, adjustments = requested, ("overridden by caller explicit target",)
    else:
        effective, adjustments = _guard_inferred_target(query, normalise_target(understood.targets))
    record["effective_targets"] = list(effective)
    record["target_adjustments"] = list(adjustments)
    return effective


def representative_vocabulary(
    vocabulary: Iterable[tuple[str, int]],
    *,
    limit: int,
    min_df: int,
) -> list[tuple[str, int]]:
    """Take a bounded repeated-term prefix from df-descending vocabulary."""
    if limit <= 0:
        return []
    selected: list[tuple[str, int]] = []
    for term, document_frequency in vocabulary:
        # Index.vocabulary is df-descending, so later entries cannot recover.
        if document_frequency < min_df:
            break
        selected.append((term, document_frequency))
        if len(selected) >= limit:
            break
    return selected


#: Candidates handed to `intent`. It costs roughly 5000 lookups per call, so
#: everything cheap runs first and this is what survives.
INTENT_CAP = 60


@dataclass(frozen=True, slots=True)
class IntentFallbackPolicy:
    """When the shared search pipeline should spend money on semantic judging."""

    min_candidates: int = 20
    tail_size: int = 5
    max_tail_ratio: float = 0.25
    max_items: int = INTENT_CAP

    def __post_init__(self) -> None:
        if self.min_candidates < 0:
            raise ValueError("min_candidates must be non-negative")
        if self.tail_size < 1:
            raise ValueError("tail_size must be positive")
        if not 0.0 <= self.max_tail_ratio <= 1.0:
            raise ValueError("max_tail_ratio must be between 0 and 1")
        if self.max_items < 1:
            raise ValueError("max_items must be positive")


DEFAULT_INTENT_FALLBACK = IntentFallbackPolicy()


class _CachingJudge:
    """Reuse identical decisions within one search, including undecided ones."""

    def __init__(self, delegate: Judge) -> None:
        self._delegate = delegate
        self._cache: dict[tuple[str, JudgeItem], Verdict | None] = {}
        self.cache_hits = 0
        self.submitted = 0

    def judge(self, concept: str, items: Sequence[JudgeItem]) -> dict[int, Verdict]:
        missing: list[JudgeItem] = []
        for item in items:
            if (concept, item) in self._cache:
                self.cache_hits += 1
            else:
                missing.append(item)
        if missing:
            self.submitted += len(missing)
            try:
                answered = self._delegate.judge(concept, missing)
            except Exception:
                # A failed batch is still an attempted decision. Cache it as
                # undecided so the public fallback does not repeat the charge.
                for item in missing:
                    self._cache[(concept, item)] = None
                raise
            for item in missing:
                self._cache[(concept, item)] = answered.get(item.symbol_id)
        return {
            item.symbol_id: verdict
            for item in items
            if (verdict := self._cache[(concept, item)]) is not None
        }


_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# File output is intentionally recognised only in a few explicit result
# forms. A broad ``file`` noun match misreads object-position prose such as
# "methods that write a file" as a request to return files.
_FILE_RESULT_CLAUSE = r"(?:containing|with|matching|that|which|whose|where|for|named)\b"
_FILE_OUTPUT_REQUEST = re.compile(
    rf"^\s*(?:find|list|show|return)\s+(?:"
    rf"(?:(?:java|python|source)\s+)*files\b|"
    rf"(?:(?:a|an|the|java|python|source)\s+)+file\b(?=\s*(?:$|[,.?!:]|{_FILE_RESULT_CLAUSE}))|"
    rf"file\b(?=\s+{_FILE_RESULT_CLAUSE})"
    rf")",
    re.IGNORECASE,
)
_WHICH_FILES_REQUEST = re.compile(r"^\s*which\s+files?\b", re.IGNORECASE)
_CHINESE_WHICH_FILES_REQUEST = re.compile(r"^\s*哪些\s*(?:[A-Za-z][A-Za-z0-9._-]*\s*)?文件")
_CHINESE_FILE_OUTPUT_REQUEST = re.compile(
    r"^\s*(?:列出|查找|找出|显示|返回)\s*"
    r"(?:[A-Za-z][A-Za-z0-9._-]*\s*)?文件(?=\s*(?:中|里|包含|引用|导入|$|[,.?!，。？！]))"
)

#: Words dropped from a query before lexical matching. Kept deliberately tiny:
#: these are the ones that carry no intent yet appear in real code (`and` is a
#: real Java identifier), so ICF alone will not push them down far enough.
#: Domain words are never listed here -- that is ICF's job, not a stoplist's.
_STOPWORDS = frozenset(
    # fmt: off
    [
        "a",
        "an",
        "the",
        "and",
        "or",
        "not",
        "of",
        "in",
        "on",
        "at",
        "to",
        "for",
        "from",
        "with",
        "by",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "that",
        "this",
        "these",
        "those",
        "it",
        "its",
        "as",
        "if",
        "then",
        "than",
        "when",
        "where",
        "which",
        "who",
        "whom",
        "what",
        "how",
        "why",
        "do",
        "does",
        "did",
        "done",
        "can",
        "could",
        "should",
        "would",
        "will",
        "shall",
        "may",
        "might",
        "must",
    ]
    # fmt: on
)


class _PlannedFailure(RuntimeError):
    """Carry a structured target through planned-route degradation."""

    def __init__(
        self,
        target: tuple[str, ...] | None,
        cause: Exception,
        understanding: dict[str, object] | None = None,
    ) -> None:
        super().__init__(str(cause))
        self.target = target
        self.cause = cause
        self.understanding = understanding


class _CodegenFailure(RuntimeError):
    """A generated-script failure that retains the last attempted artifact."""

    def __init__(
        self,
        message: str,
        *,
        source: str,
        diagnostics: Sequence[str] = (),
    ) -> None:
        super().__init__(message)
        self.source = source
        self.diagnostics = tuple(diagnostics)


@dataclass(frozen=True, slots=True)
class Hit:
    """One result, with enough to act on and enough to doubt it."""

    rank: int
    symbol_id: int
    name: str
    kind: str
    file: str
    line: int
    score: float
    why: str = ""
    container: str = ""
    qualified_name: str = ""
    language: str = ""
    parse_status: str = "complete"

    def __str__(self) -> str:
        where = f"{self.file}:{self.line}"
        return f"{self.rank:>3}. {self.kind:<11} {self.name:<38} {where:<52} {self.score:.3f}"


@dataclass(frozen=True, slots=True)
class CodegenSupplementation:
    """Keep original codegen hits and distinguish optional lexical additions."""

    primary_hits: tuple[Hit, ...]
    attempted: bool
    supplemented_symbol_ids: tuple[int, ...] = ()
    error: str | None = None
    rejected_symbol_ids: tuple[int, ...] = ()


@dataclass
class SearchResult:
    """Results plus the requested route's artifact and diagnostics.

    After degradation, ``route`` names the fallback that produced ``hits`` while
    ``script`` retains the last generated artifact that failed before fallback.
    """

    query: str
    hits: list[Hit] = field(default_factory=list)
    route: str = ""
    script: str = ""
    notes: list[str] = field(default_factory=list)
    target: tuple[str, ...] = ()
    elapsed: float = 0.0
    supplementation: CodegenSupplementation | None = None
    understanding: dict[str, object] | None = None
    runtime: dict[str, object] | None = None
    rerank: dict[str, object] | None = None
    pre_rerank_hits: tuple[Hit, ...] = ()
    pipeline: dict[str, object] | None = None

    def __len__(self) -> int:
        return len(self.hits)

    def __iter__(self):  # type: ignore[no-untyped-def]
        return iter(self.hits)

    def explain(self) -> str:
        """Everything about this run: route, timing, the script, the results."""
        lines = [
            f"query : {self.query}",
            f"route : {self.route}   {len(self.hits)} hits in {self.elapsed:.2f}s",
            f"target: {'/'.join(self.target) if self.target else 'default (non-file)'}",
        ]
        lines += [f"note  : {n}" for n in self.notes]
        if self.script:
            lines += ["", "-- script " + "-" * 60, self.script.rstrip(), "-" * 70]
        lines += ["", *[str(h) for h in self.hits]]
        return "\n".join(lines)


def _with_token_usage(function):
    """Account for the whole route, including repairs, judging and degradation."""

    @wraps(function)
    def tracked(*args, **kwargs):
        defaults = function.__kwdefaults__
        requested = kwargs.get("route", defaults["route"])
        judge = kwargs.get("judge", defaults["judge"])
        llm = kwargs.get("llm", defaults["llm"])
        started = time.perf_counter()
        with track_usage() as tracker:

            def runtime(elapsed):
                usage = (
                    tracker.snapshot()
                    if tracker.calls
                    else (zero_token_usage() if requested == "lexical" and not judge else None)
                )
                return (
                    {
                        "model_requested": getattr(llm, "model", None),
                        "usage_available": usage.usage_available,
                        "search_elapsed_ms": elapsed * 1000,
                        "token_usage": usage.to_dict(),
                    }
                    if usage is not None
                    else None
                )

            try:
                result = function(*args, **kwargs)
            except Exception as error:
                # Preserve the original exception type while making paid costs
                # available to evaluators even if final ranking/materialization fails.
                error.codesense_runtime = runtime(time.perf_counter() - started)
                raise
            result.runtime = runtime(result.elapsed)
            return result

    return tracked


@_with_token_usage
def search(
    query: str,
    ctx: EvalContext,
    *,
    project: str = "",
    vocabulary: Sequence[tuple[str, int]] = (),
    llm: Any = None,
    route: str = "codegen",
    limit: int = 20,
    judge: bool = False,
    intent_fallback: IntentFallbackPolicy = DEFAULT_INTENT_FALLBACK,
    target: str | Sequence[str] | None = None,
    trace: bool = True,
    max_codegen_repairs: int = 1,
    enable_probe: bool = True,
    probe_config: ProbeConfig | None = None,
    precomputed_brief: RetrievalBrief | None = None,
    expansion_margin: object = UNSET,
    rerank_pool_limit: object = UNSET,
    pool_margin: object = UNSET,
    enable_candidate_expansion: bool = True,
    rerank: bool = False,
    rerank_min_keep: int = DEFAULT_RERANK_MIN_KEEP,
    source_root: Path | None = None,
    candidate_pipeline_version: str = DEFAULT_PIPELINE_VERSION,
    pool_strategy: str = DEFAULT_POOL_STRATEGY,
) -> SearchResult:
    """Run a query.

    ``llm`` is a `codesense.llm.LlmConfig`; without one the route degrades to
    `lexical` rather than failing -- a search that works without a key is worth
    more than one that refuses.

    ``judge`` lets generated/planned scripts execute the real `intent`
    operator and enables the shared low-confidence fallback. Off by default
    because it is the one operator that costs money per result, and because
    under a recall metric it can only remove candidates.

    ``trace`` prints compact progress events for route stages and operators.
    It is on by default so long-running searches remain observable; callers
    that require quiet stdout can pass ``trace=False``.

    ``max_codegen_repairs`` bounds LLM repair calls after static validation
    failures and eligible runtime failures. Paid intent executions are never
    blindly replayed.

    ``enable_probe`` and ``probe_config`` control only ultra-codegen's local
    index probe. ``precomputed_brief`` skips its first model stage, so paired
    experiments can reuse an identical typed brief without mutating it.

    ``expansion_margin`` controls Stage 1 structural expansion window
    (``W = limit + expansion_margin``) independently from ``rerank_pool_limit``
    (``B``, Stage 2B S6 pool cap). ``pool_margin`` is retained only as a
    standalone legacy alias mapping to ``expansion_margin = m, B = K + m``.

    """
    if route not in ROUTES:
        raise ValueError(f"route must be one of {ROUTES}, got {route!r}")
    if candidate_pipeline_version not in PIPELINE_VERSIONS:
        raise ValueError(
            f"candidate_pipeline_version must be one of {PIPELINE_VERSIONS}, "
            f"got {candidate_pipeline_version!r}"
        )
    if pool_strategy not in ONLINE_POOL_STRATEGIES:
        raise ValueError(
            f"online search supports pool_strategy in {ONLINE_POOL_STRATEGIES}, "
            f"got {pool_strategy!r}"
        )
    budgets = resolve_candidate_budgets(
        limit,
        expansion_margin=expansion_margin,
        rerank_pool_limit=rerank_pool_limit,
        pool_margin=pool_margin,
    )
    if not isinstance(enable_candidate_expansion, bool):
        raise ValueError("enable_candidate_expansion must be a bool")
    if not isinstance(rerank, bool):
        raise ValueError("rerank must be a bool")
    if (
        isinstance(rerank_min_keep, bool)
        or not isinstance(rerank_min_keep, int)
        or rerank_min_keep < 0
    ):
        raise ValueError("rerank_min_keep must be a non-negative integer")
    if max_codegen_repairs < 0:
        raise ValueError("max_codegen_repairs must be non-negative")
    started = time.perf_counter()
    progress: Progress | None = _write_progress if trace else None
    _notify(
        progress,
        "search.start",
        route=route,
        target=target if target is not None else "auto",
        limit=limit,
        query=_short_query(query),
    )
    target_was_explicit = target is not None
    # ``None`` means no route has decided yet; ``()`` is a deliberate empty
    # target and must not be replaced by lexical inference later.
    requested_target = normalise_target(target) if target_was_explicit else None
    judge_cache: _CachingJudge | None = None
    if judge and not isinstance(ctx.judge, NullJudge):
        judge_cache = _CachingJudge(ctx.judge)
        ctx = replace(ctx, judge=judge_cache)
    if llm is None and route != "lexical":
        _log.info("no LLM configured; falling back to the lexical route")
        _notify(progress, "route.fallback", route=route, fallback="lexical", reason="no LLM")
        route = "lexical"

    brief = None
    probe = None
    understanding_record = None
    route_target_hint = None
    preparation_notes: list[str] = []
    if route == "ultra-codegen":
        if not isinstance(enable_probe, bool):
            raise ValueError("enable_probe must be a bool")
        if probe_config is not None and not isinstance(probe_config, ProbeConfig):
            raise TypeError("probe_config must be a ProbeConfig")
        if precomputed_brief is not None and not isinstance(precomputed_brief, RetrievalBrief):
            raise TypeError("precomputed_brief must be a RetrievalBrief")
        brief, understanding_record = _extract_retrieval_brief(
            query,
            project,
            vocabulary,
            llm,
            progress,
            languages=ctx.languages,
            precomputed=precomputed_brief,
        )
        if brief is None:
            reason = str(understanding_record["error"])
            preparation_notes.append(
                f"ultra-codegen understanding failed ({reason}); fell back to codegen"
            )
            _notify(progress, "route.fallback", route=route, fallback="codegen", reason=reason)
            route = "codegen"
        else:
            route_target_hint = _resolve_understanding_target(
                query, brief, understanding_record, requested_target
            )
            if route_target_hint != normalise_target(brief.targets):
                # Runtime kinds expand aliases; the advisory IR uses annotation
                # for annotation_type. Keep enum values valid for JSON dumping.
                brief = brief.model_copy(
                    update={
                        "targets": [
                            TargetKind("annotation" if kind == "annotation_type" else kind)
                            for kind in route_target_hint
                        ]
                    }
                )
            if enable_probe:
                _notify(progress, "ultra-codegen.probe.start")
                probe_started = time.perf_counter()
                try:
                    probe = probe_brief(
                        _to_probe_input(query, brief, route_target_hint), ctx, probe_config
                    )
                    understanding_record.update(
                        probe_status="completed",
                        probe=probe.to_dict(),
                        probe_truncated=probe.truncated,
                    )
                    _notify(
                        progress,
                        "ultra-codegen.probe.done",
                        zero_hits=probe.zero_hits,
                        truncated=probe.truncated,
                    )
                except Exception as exc:  # noqa: BLE001 -- retain successful Brief on probe failure
                    probe = None
                    error = f"{type(exc).__name__}: {exc}"
                    understanding_record.update(
                        probe_status="failed", probe_error=error, probe=None
                    )
                    preparation_notes.append(
                        f"ultra-codegen probe failed ({error}); continued Brief-only"
                    )
                    _notify(progress, "ultra-codegen.probe.failed", reason=error)
                understanding_record["probe_elapsed"] = time.perf_counter() - probe_started

    # A model hint is not a caller override. In particular, an empty tuple is
    # an explicit model decision which must survive lexical degradation.
    runner_target = requested_target if target_was_explicit else route_target_hint
    runner = {
        "codegen": _codegen,
        "ultra-codegen": _codegen,
        "planned": _planned,
        "lexical": _lexical,
    }[route]
    trailing_top_info: dict[str, object] = {}
    if route in CODEGEN_ROUTES:
        codegen_kwargs: dict[str, Any] = {
            "max_repairs": max_codegen_repairs,
            "pipeline_version": candidate_pipeline_version,
            "trailing_top_out": trailing_top_info,
        }
        if candidate_pipeline_version == "v1":
            codegen_kwargs["candidate_limit"] = max(
                CODEGEN_CANDIDATE_LIMIT, budgets.expansion_window
            )
        runner = partial(runner, **codegen_kwargs)
        if brief is not None:
            runner = partial(runner, brief=brief, probe=probe)
    _notify(progress, "route.start", route=route)
    try:
        outcome = runner(
            query,
            ctx,
            project,
            vocabulary,
            llm,
            runner_target,
            target_was_explicit,
            judge,
            limit,
            progress,
        )
        # Planned alone carries its semantic-stage record. Keep the original
        # four-field runner contract usable by other routes and older adapters.
        if len(outcome) == 5:
            frag, script, notes, route_target, understanding_record = outcome
        else:
            frag, script, notes, route_target = outcome
    except _CodegenFailure as exc:
        _log.exception("route %s failed", route)
        _notify(
            progress,
            "route.fallback",
            route=route,
            fallback="lexical",
            reason=str(exc),
        )
        frag, fallback_script, notes, route_target = _lexical(
            query,
            ctx,
            project,
            vocabulary,
            None,
            runner_target,
            target_was_explicit,
            judge,
            limit,
            progress,
        )
        script = exc.source or fallback_script
        notes = [
            f"{route} failed ({exc}); fell back to lexical",
            *(f"codegen diagnostic: {diagnostic}" for diagnostic in exc.diagnostics),
            *notes,
        ]
        route = "lexical"
    except _PlannedFailure as exc:
        understanding_record = exc.understanding
        _log.exception("route %s failed", route)
        _notify(
            progress,
            "route.fallback",
            route=route,
            fallback="lexical",
            reason=f"{type(exc.cause).__name__}: {exc.cause}",
        )
        fallback_target = requested_target if target_was_explicit else exc.target
        frag, script, notes, route_target = _lexical(
            query,
            ctx,
            project,
            vocabulary,
            None,
            fallback_target,
            target_was_explicit,
            judge,
            limit,
            progress,
        )
        notes = [
            f"{route} failed ({type(exc.cause).__name__}: {exc.cause}); fell back to lexical",
            *notes,
        ]
        route = "lexical"
    except Exception as exc:  # noqa: BLE001 -- a failed route degrades, never crashes
        _log.exception("route %s failed", route)
        _notify(
            progress,
            "route.fallback",
            route=route,
            fallback="lexical",
            reason=f"{type(exc).__name__}: {exc}",
        )
        frag, script, notes, route_target = _lexical(
            query,
            ctx,
            project,
            vocabulary,
            None,
            runner_target,
            target_was_explicit,
            judge,
            limit,
            progress,
        )
        notes = [f"{route} failed ({type(exc).__name__}: {exc}); fell back to lexical", *notes]
        route = "lexical"

    if understanding_record is not None and understanding_record["status"] == "completed":
        preparation_notes.extend(understanding_record["target_adjustments"])
    notes = [*preparation_notes, *notes]
    _notify(progress, "route.done", route=route, candidates=len(frag), target=route_target)

    effective_target = (
        requested_target
        if target_was_explicit
        else route_target
        if route_target is not None
        else _query_target(query)
    )
    _notify(progress, "target.resolved", target=effective_target or "default")
    before_target = len(frag)
    _notify(
        progress,
        "target.enforce.start",
        target=effective_target or "default",
        candidates=before_target,
    )
    frag = _enforce_target(frag, ctx, effective_target, progress=progress)
    _notify(
        progress,
        "target.enforce.done",
        target=effective_target or "default",
        candidates=before_target,
        actual=len(frag),
    )
    public_intent_rejected: frozenset[int] = frozenset()
    public_intent_stats: dict[str, object] = {
        "triggered": False,
        "before_count": len(frag),
        "submitted_count": 0,
        "after_count": len(frag),
        "rejected_count": 0,
    }
    if judge:
        if isinstance(ctx.judge, NullJudge):
            _notify(progress, "intent.fallback.skip", reason="no semantic judge configured")
        else:
            decision = _intent_fallback_decision(
                frag,
                limit,
                intent_fallback,
                ctx=ctx,
                target=effective_target,
            )
            if decision.trigger:
                before_judge = len(frag)
                cache_hits_before = judge_cache.cache_hits if judge_cache is not None else 0
                submitted_before = judge_cache.submitted if judge_cache is not None else 0
                _notify(
                    progress,
                    "intent.fallback.trigger",
                    reason=decision.reason,
                    candidates=before_judge,
                )
                _notify(progress, "operator.start", name="intent", candidates=before_judge)
                judged_started = time.perf_counter()
                frag, notes, public_intent_rejected, public_intent_stats = _judge(
                    frag,
                    query,
                    ctx,
                    notes,
                    reason=decision.reason,
                    max_items=intent_fallback.max_items,
                    ranking_ctx=ctx,
                    target=effective_target,
                )
                _notify(
                    progress,
                    "operator.done",
                    name="intent",
                    candidates=before_judge,
                    actual=len(frag),
                    cache_hits=(
                        judge_cache.cache_hits - cache_hits_before if judge_cache is not None else 0
                    ),
                    submitted=(
                        judge_cache.submitted - submitted_before
                        if judge_cache is not None
                        else int(public_intent_stats["submitted_count"])
                    ),
                    elapsed=time.perf_counter() - judged_started,
                )
            else:
                _notify(progress, "intent.fallback.skip", reason=decision.reason)
    if route == "lexical" and effective_target:
        notes = [
            *notes,
            "requested target is a lexical approximation; relation semantics were not verified",
        ]

    bundle = finalize_deterministic_candidates(
        frag,
        ctx=ctx,
        query=query,
        route=route,
        target=effective_target,
        limit=budgets.limit,
        expansion_margin=budgets.expansion_margin,
        rerank_pool_limit=budgets.rerank_pool_limit,
        enable_candidate_expansion=enable_candidate_expansion,
        project=project,
        vocabulary=vocabulary,
        judge=judge,
        progress=progress,
        build_pool=rerank and llm is not None,
        pipeline_version=candidate_pipeline_version,
        pool_strategy=pool_strategy,
        excluded_ids=public_intent_rejected,
    )
    expanded = bundle.expanded
    hits = list(bundle.final_hits)
    supplementation = bundle.supplementation
    notes = [*notes, *bundle.notes]

    rerank_record: dict[str, object] | None = None
    pre_rerank_hits: tuple[Hit, ...] = ()
    if rerank and route != "lexical" and budgets.limit > 0 and hits:
        pre_rerank_hits = tuple(hits)
        if llm is None:
            rerank_record = {
                "enabled": True,
                "status": "skipped",
                "elapsed": 0.0,
                "input_candidates": len(hits),
                "output_count": len(hits),
                "dropped_count": 0,
                "error": "no LLM configured",
            }
        else:
            backfill_ids = (
                frozenset(supplementation.supplemented_symbol_ids)
                if supplementation is not None
                else frozenset()
            )
            hits, rerank_record, rerank_notes = _rerank_snippets(
                query,
                static_hits=hits,
                frag=expanded.frag if expanded is not None else frag,
                expanded=expanded,
                ctx=ctx,
                target=effective_target,
                llm=llm,
                limit=budgets.limit,
                pool_limit=budgets.rerank_pool_limit,
                ordered_ids=bundle.rerank_pool_ids,
                min_keep=rerank_min_keep,
                backfill_ids=backfill_ids,
                source_root=source_root,
                progress=progress,
                candidate_view=bundle.candidate_view,
            )
            notes = [*notes, *rerank_notes]

    rerank_denoised = rerank_record is not None and rerank_record.get("status") in {
        "completed",
        "completed_topped_up",
    }
    # When rerank actively denoised a non-starved pool, keep supplementation=None
    # (matching prior semantics and avoiding mismatched primary vs denoised hits).
    # When backfill actually ran before rerank, retain supplementation for audit.
    if rerank_denoised and supplementation is not None and not supplementation.attempted:
        supplementation = None
    elapsed = time.perf_counter() - started
    if ctx.parse_diagnostics:
        files = {item.file for item in ctx.parse_diagnostics}
        returned = {hit.file for hit in hits} & files
        notes = [
            *notes,
            (
                f"partial parse: {len(ctx.parse_diagnostics)} diagnostics in {len(files)} files; "
                f"{len(returned)} affected files returned; recovered results may be incomplete"
            ),
        ]
    pipeline_meta: dict[str, object] = {
        "candidate_pipeline_version": candidate_pipeline_version,
        "pool_strategy": pool_strategy,
        "enable_candidate_expansion": enable_candidate_expansion,
        "limit": budgets.limit,
        "expansion_margin": budgets.expansion_margin,
        "expansion_window": budgets.expansion_window,
        "rerank_pool_limit": budgets.rerank_pool_limit,
        "effective_target": list(effective_target),
        "public_intent": public_intent_stats,
    }
    if trailing_top_info:
        pipeline_meta["trailing_top"] = dict(trailing_top_info)
    _notify(progress, "search.done", route=route, hits=len(hits), elapsed=elapsed)
    return SearchResult(
        query=query,
        hits=hits,
        route=route,
        script=script,
        notes=notes,
        target=effective_target,
        elapsed=elapsed,
        supplementation=supplementation,
        understanding=understanding_record,
        rerank=rerank_record,
        pre_rerank_hits=pre_rerank_hits,
        pipeline=pipeline_meta,
    )


def _backfill_codegen(
    primary_hits: Sequence[Hit],
    query: str,
    ctx: EvalContext,
    *,
    project: str,
    vocabulary: Sequence[tuple[str, int]],
    target: tuple[str, ...],
    limit: int,
    judge: bool,
    progress: Progress | None,
    excluded_ids: frozenset[int] = frozenset(),
) -> tuple[list[Hit], CodegenSupplementation, list[str]]:
    """Append one lexical batch without rerunning or replacing primary results."""
    primary = tuple(primary_hits)
    missing = limit - len(primary)
    if missing <= 0:
        return list(primary), CodegenSupplementation(primary, attempted=False), []
    _notify(progress, "codegen.backfill.start", primary=len(primary), missing=missing)
    try:
        lexical, _, _, _ = _lexical(
            query,
            ctx,
            project,
            vocabulary,
            None,
            target,
            True,
            False,
            limit,
            progress,
        )
        lexical = _enforce_target(lexical, ctx, target, progress=progress)
        seen_ids = {hit.symbol_id for hit in primary} | set(excluded_ids)
        seen_files = {
            posixpath.normpath(hit.file.replace("\\", "/")) for hit in primary if hit.kind == "file"
        }
        additions: list[Hit] = []
        # Rank the complete lexical pool once; duplicates and rejected IDs must not consume slots.
        for hit in _rank(lexical, len(lexical), ctx=ctx, target=target):
            file_key = posixpath.normpath(hit.file.replace("\\", "/"))
            if hit.symbol_id in seen_ids or (hit.kind == "file" and file_key in seen_files):
                continue
            seen_ids.add(hit.symbol_id)
            if hit.kind == "file":
                seen_files.add(file_key)
            additions.append(hit)
            if len(additions) >= missing:
                break
        rejected_ids: tuple[int, ...] = ()
        if judge and additions:
            if isinstance(ctx.judge, NullJudge):
                _notify(
                    progress, "codegen.backfill.judge.skip", reason="no semantic judge configured"
                )
            else:
                # Only this new batch is judged. Preserve lexical scores/order and
                # never refill slots rejected by intent (no paid retry loop).
                candidates = lexical.induced(hit.symbol_id for hit in additions)
                accepted = intent(
                    candidates,
                    query,
                    ctx,
                    max_items=missing,
                    batch_size=len(additions),
                )
                rejected_ids = tuple(
                    hit.symbol_id for hit in additions if hit.symbol_id not in accepted.nodes
                )
                additions = [hit for hit in additions if hit.symbol_id in accepted.nodes]
        hits = [replace(hit, rank=rank) for rank, hit in enumerate((*primary, *additions), 1)]
        state = CodegenSupplementation(
            primary,
            attempted=True,
            supplemented_symbol_ids=tuple(hit.symbol_id for hit in additions),
            rejected_symbol_ids=rejected_ids,
        )
        _notify(progress, "codegen.backfill.done", added=len(additions), actual=len(hits))
        return (
            hits,
            state,
            [
                f"lexical backfill added {len(additions)} candidates; "
                "original script relations not verified"
            ],
        )
    except Exception as exc:  # noqa: BLE001 -- optional backfill must retain primary
        error = f"{type(exc).__name__}: {exc}"
        _notify(progress, "codegen.backfill.failed", reason=error)
        return (
            list(primary),
            CodegenSupplementation(primary, attempted=True, error=error),
            [f"lexical backfill failed ({error}); retained primary codegen results"],
        )


def _write_progress(stage: str, **fields: object) -> None:
    """Print one compact, immediately visible search progress event."""
    details = " ".join(f"{name}={_progress_value(value)}" for name, value in fields.items())
    suffix = f" {details}" if details else ""
    print(f"[codesense.search] {stage}{suffix}", flush=True)


def _notify(progress: Progress | None, stage: str, **fields: object) -> None:
    if progress is not None:
        progress(stage, **fields)


def _progress_value(value: object) -> str:
    if isinstance(value, float):
        return f"{value:.4f}s"
    return repr(value)


def _short_query(query: str, limit: int = 160) -> str:
    compact = " ".join(query.split())
    return compact if len(compact) <= limit else f"{compact[: limit - 1]}…"


def _query_target(query: str) -> tuple[str, ...]:
    """Infer a file result only from narrow, explicit output wording."""
    if (
        _FILE_OUTPUT_REQUEST.search(query)
        or _WHICH_FILES_REQUEST.search(query)
        or _CHINESE_WHICH_FILES_REQUEST.search(query)
        or _CHINESE_FILE_OUTPUT_REQUEST.search(query)
    ):
        return ("file",)
    return ()


def _enforce_target(
    frag: Frag,
    ctx: EvalContext,
    target: tuple[str, ...],
    *,
    progress: Progress | None = None,
) -> Frag:
    """Apply the same hard output contract after every route and fallback."""
    if not target:
        return frag.induced(sid for sid, element in frag.nodes.items() if element.kind != "file")
    # A mixed target containing ``file`` must still add owner files even when
    # every current declaration already satisfies another requested kind.
    if "file" not in target and all(element.kind in target for element in frag.nodes.values()):
        return frag
    if target == ("file",) and all(element.kind == "file" for element in frag.nodes.values()):
        return frag
    direct_kinds = tuple(kind for kind in target if kind != "file")
    direct = frag.induced(
        symbol_id for symbol_id, element in frag.nodes.items() if element.kind in direct_kinds
    )
    if "file" not in target:
        return direct
    traced_project = _traced_operator("project", project_frag, progress)
    files = traced_project(frag, ctx, edge="in_file", kind="file", include_self=True)
    return direct | files


def _returned_target(frag: Frag) -> tuple[str, ...] | None:
    """Recognise a generated script that explicitly returned only file nodes."""
    if frag and all(element.kind == "file" for element in frag.nodes.values()):
        return ("file",)
    return None


def _kind_multipliers(
    ctx: EvalContext,
    target: tuple[str, ...] | None,
) -> Mapping[str, float] | None:
    """Softly demote local state unless it is part of the requested answer kind."""
    return low_priority_kind_multipliers(ctx, target)


def _ranking_options(ctx: EvalContext | None, target: tuple[str, ...] | None) -> dict[str, Any]:
    """One policy for script cuts, final ranking and bounded semantic judging."""
    if ctx is None:
        return {}
    return {
        "dedup_cross_unit": ctx.dedup_cross_unit_terms,
        "kind_multipliers": _kind_multipliers(ctx, target),
    }


def _materialise_ordered(
    frag: Frag,
    ordered_ids: Sequence[int],
    *,
    ctx: EvalContext | None = None,
    target: tuple[str, ...] = (),
    score_overrides: Mapping[int, float] | None = None,
    base_scores: Mapping[int, float] | None = None,
    fallback_hits: Mapping[int, Hit] | None = None,
) -> list[Hit]:
    """Build ranked ``Hit`` rows preserving an already protected symbol order."""
    options = _ranking_options(ctx, target)
    found: list[Hit] = []
    for rank, symbol_id in enumerate(ordered_ids, 1):
        element = frag.nodes.get(symbol_id)
        if element is None:
            # Preserve pre-rerank backfilled hits whose symbols live outside ``frag``.
            if fallback_hits is not None and symbol_id in fallback_hits:
                found.append(replace(fallback_hits[symbol_id], rank=rank))
            continue
        if base_scores is not None and symbol_id in base_scores:
            score = base_scores[symbol_id]
        elif score_overrides is not None and symbol_id in score_overrides:
            score = score_overrides[symbol_id]
        else:
            score = rank_score(frag, symbol_id, **options)
        found.append(
            Hit(
                rank=rank,
                symbol_id=symbol_id,
                name=element.name,
                kind=element.kind,
                file=element.file,
                line=element.span[0] if element.span else 0,
                score=round(score, 4),
                why=_why(frag, symbol_id),
                container=element.container,
                qualified_name=element.qualified_name,
                language=element.language,
                parse_status=element.parse_status,
            )
        )
    return found


@dataclass(frozen=True, slots=True)
class RerankPoolEntry:
    candidate_id: int
    symbol_id: int
    source: str
    hit: Hit
    sources: tuple[str, ...] = ()
    raw_score: float = 0.0


class CandidatePoolView:
    """Shared read-only lookup across S5 hits, full legal S, and expanded S3.

    Allows Stage 2B pool building, snippet reading, ``_why`` rendering,
    post-rerank materialisation, and offline freeze exports to access out-of-
    window candidates in ``S - S3`` without copying ``S`` or losing symbols.
    """

    def __init__(
        self,
        *,
        enforced_frag: Frag,
        expanded: ExpandedPool | None,
        static_hits: Sequence[Hit],
        backfill_ids: frozenset[int],
        ctx: EvalContext,
        target: tuple[str, ...],
    ) -> None:
        self.enforced_frag = enforced_frag
        self.expanded = expanded
        self.static_by_id: dict[int, Hit] = {hit.symbol_id: hit for hit in static_hits}
        self.backfill_ids = backfill_ids
        self.ctx = ctx
        self.target = target
        self._options = _ranking_options(ctx, target)
        self._extra_elements: dict[int, Element] = {}
        self._suffix_scores: dict[int, float] = {}

    def ensure_elements(self, symbol_ids: Sequence[int]) -> None:
        """Batch-fetch metadata only for selected IDs absent from S and S3."""
        exp_nodes = self.expanded.frag.nodes if self.expanded is not None else None
        missing = [
            sid
            for sid in symbol_ids
            if sid not in self.enforced_frag.nodes
            and (exp_nodes is None or sid not in exp_nodes)
            and sid not in self._extra_elements
        ]
        if missing:
            self._extra_elements.update(self.ctx.symbols.get_many(missing))

    def element(self, symbol_id: int) -> Element | None:
        el = self.enforced_frag.nodes.get(symbol_id)
        if el is not None:
            return el
        if self.expanded is not None:
            el = self.expanded.frag.nodes.get(symbol_id)
            if el is not None:
                return el
        el = self._extra_elements.get(symbol_id)
        if el is not None:
            return el
        el = self.ctx.symbols.get(symbol_id)
        if el is not None:
            self._extra_elements[symbol_id] = el
        return el

    def evidence(self, symbol_id: int) -> Evidence:
        """Return deduplicated evidence from S, S3, or both without mutating Frags."""
        in_s = symbol_id in self.enforced_frag.nodes
        in_s3 = self.expanded is not None and symbol_id in self.expanded.frag.nodes
        if in_s and in_s3:
            assert self.expanded is not None
            if symbol_id in self.expanded.base_scores:
                # Base-window nodes in S3 already merged S evidence with additions.
                return self.expanded.frag.evidence_for(symbol_id)
            return self.enforced_frag.evidence_for(symbol_id).merge(
                self.expanded.frag.evidence_for(symbol_id)
            )
        if in_s:
            return self.enforced_frag.evidence_for(symbol_id)
        if in_s3:
            assert self.expanded is not None
            return self.expanded.frag.evidence_for(symbol_id)
        return Evidence()

    def why(self, symbol_id: int) -> str:
        if symbol_id in self.backfill_ids and symbol_id in self.static_by_id:
            return self.static_by_id[symbol_id].why
        element = self.element(symbol_id)
        return _why_from_evidence(element, self.evidence(symbol_id))

    def sources(self, symbol_id: int) -> tuple[str, ...]:
        """Return all contributing sources; dual-source IDs keep both tags."""
        if symbol_id in self.backfill_ids:
            return ("backfill",)
        tags: list[str] = []
        if symbol_id in self.enforced_frag.nodes:
            tags.append("base")
        if self.expanded is not None:
            if symbol_id in self.expanded.rollup_added_ids:
                tags.append("rollup")
            if symbol_id in self.expanded.cluster_added_ids:
                tags.append("cluster")
        return tuple(tags) if tags else ("base",)

    def primary_source(self, symbol_id: int) -> str:
        return _candidate_source(symbol_id, self.expanded, self.backfill_ids)

    def suffix_score(self, symbol_id: int) -> float:
        """Unrounded competitive base score for S6 suffix candidates.

        Symbols present in both S and expansion additions take max(S, addition)
        rather than summing the two channels.
        """
        cached = self._suffix_scores.get(symbol_id)
        if cached is not None:
            return cached
        s_score: float | None = None
        if symbol_id in self.enforced_frag.nodes:
            if self.expanded is not None and symbol_id in self.expanded.base_scores:
                s_score = self.expanded.base_scores[symbol_id]
            else:
                s_score = rank_score(self.enforced_frag, symbol_id, **self._options)
        add_score: float | None = None
        if self.expanded is not None and symbol_id in self.expanded.addition_scores:
            add_score = self.expanded.addition_scores[symbol_id]
        if s_score is not None and add_score is not None:
            score = max(s_score, add_score)
        elif s_score is not None:
            score = s_score
        elif add_score is not None:
            score = add_score
        else:
            score = 0.0
        self._suffix_scores[symbol_id] = score
        return score

    def raw_score(self, symbol_id: int) -> float:
        """Exact unrounded score (static score for S5 prefix, suffix_score otherwise)."""
        if symbol_id in self.static_by_id:
            if self.expanded is not None and symbol_id in self.expanded.base_scores:
                return self.expanded.base_scores[symbol_id]
            if self.expanded is not None and symbol_id in self.expanded.addition_scores:
                return self.expanded.addition_scores[symbol_id]
            if symbol_id in self.enforced_frag.nodes:
                return rank_score(self.enforced_frag, symbol_id, **self._options)
            return self.static_by_id[symbol_id].score
        return self.suffix_score(symbol_id)

    def materialise_ordered(self, ordered_ids: Sequence[int]) -> list[Hit]:
        """Materialise ranked Hits across S5, S3, and out-of-window S candidates."""
        self.ensure_elements(ordered_ids)
        found: list[Hit] = []
        for rank, symbol_id in enumerate(ordered_ids, 1):
            static_hit = self.static_by_id.get(symbol_id)
            if static_hit is not None:
                found.append(replace(static_hit, rank=rank))
                continue
            element = self.element(symbol_id)
            if element is None:
                continue
            found.append(
                Hit(
                    rank=rank,
                    symbol_id=symbol_id,
                    name=element.name,
                    kind=element.kind,
                    file=element.file,
                    line=element.span[0] if element.span else 0,
                    score=round(self.suffix_score(symbol_id), 4),
                    why=self.why(symbol_id),
                    container=element.container,
                    qualified_name=element.qualified_name,
                    language=element.language,
                    parse_status=element.parse_status,
                )
            )
        return found


@dataclass(frozen=True, slots=True)
class DeterministicStageBundle:
    """Shared snapshots after target enforcement and optional intent judging."""

    target: tuple[str, ...]
    enforced_frag: Frag
    expanded: ExpandedPool | None
    static_hits: tuple[Hit, ...]
    final_hits: tuple[Hit, ...]
    supplementation: CodegenSupplementation | None
    rerank_pool_ids: tuple[int, ...]
    rerank_pool_entries: tuple[RerankPoolEntry, ...]
    notes: tuple[str, ...]
    candidate_view: CandidatePoolView | None = None
    excluded_ids: frozenset[int] = frozenset()
    pool_diagnostics: Mapping[str, object] | None = None


def _matches_target(element: Element, target: tuple[str, ...]) -> bool:
    """Re-verify hard target contract before admitting any suffix candidate into S6."""
    if not target:
        return element.kind != "file"
    allowed = element_kinds(target)
    return allowed is None or element.kind in allowed


def _candidate_source(sid, expanded, backfill_ids):
    if sid in backfill_ids:
        return "backfill"
    if expanded and sid in expanded.rollup_added_ids:
        return "rollup"
    if expanded and sid in expanded.cluster_added_ids:
        return "cluster"
    return "base"


def _build_rerank_pool_ids(static_hits, frag, expanded, *, ctx, target, pool_limit) -> list[int]:
    """V1 pool builder: preserve static prefix and fill spare slots from expanded/base frag."""
    if len(static_hits) >= pool_limit:
        return [h.symbol_id for h in static_hits[:pool_limit]]
    options = _ranking_options(ctx, target)
    # Build ordered pre-screened pool up to pool_limit: static Top-K first, then
    # remaining expanded/base candidates sorted by static score.
    ordered_ids: list[int] = [hit.symbol_id for hit in static_hits]
    seen = set(ordered_ids)
    extras = sorted(
        (
            (
                (
                    expanded.addition_scores[sid]
                    if expanded is not None and sid in expanded.addition_scores
                    else rank_score(frag, sid, **options)
                ),
                -sid,
            )
            for sid in frag.nodes
            if sid not in seen
        ),
        reverse=True,
    )
    for _, neg_sid in extras:
        if len(ordered_ids) >= pool_limit:
            break
        sid = -neg_sid
        ordered_ids.append(sid)
        seen.add(sid)

    return ordered_ids


def collect_pool_suffix(
    view: CandidatePoolView,
    prefix_ids: Sequence[int],
    *,
    target: tuple[str, ...],
    excluded_ids: frozenset[int] = frozenset(),
) -> tuple[list[int], dict[int, float]]:
    """Collect deduplicated legal suffix candidates from ``(S ∪ S3) − prefix_ids`` and score them.

    Shared by online V2 ``A0`` pool construction and offline candidate-pool
    experiments so both paths enumerate the exact same legal universe and
    unrounded dual-source scores.
    """
    seen = set(prefix_ids)
    suffix_ids: list[int] = []
    suffix_scores: dict[int, float] = {}
    expanded = view.expanded

    def consider(sid: int, element: Element) -> None:
        if sid in seen or sid in excluded_ids:
            return
        if not _matches_target(element, target):
            return
        seen.add(sid)
        suffix_ids.append(sid)
        suffix_scores[sid] = view.suffix_score(sid)

    for sid, element in view.enforced_frag.nodes.items():
        consider(sid, element)
    if expanded is not None:
        for sid, element in expanded.frag.nodes.items():
            consider(sid, element)
    return suffix_ids, suffix_scores


def _build_v2_rerank_pool_ids(
    static_hits: Sequence[Hit],
    view: CandidatePoolView,
    *,
    target: tuple[str, ...],
    pool_limit: int,
    excluded_ids: frozenset[int] = frozenset(),
    pool_selector: Callable[..., tuple[list[int], Mapping[str, object] | None]] | None = None,
) -> tuple[list[int], Mapping[str, object] | None]:
    """V2 pool builder: lock S5 verbatim, then select suffix from (S ∪ S3) − S5.

    A0 uses a bounded heap (O(N log(B-K))) instead of sorting the full tail.
    Offline P1 experiments can inject ``pool_selector`` for A1..A5 while keeping
    identical S5 prefix, legal suffix universe, and base scores.
    """
    if pool_limit <= 0:
        return [], None
    prefix_ids = [hit.symbol_id for hit in static_hits[:pool_limit]]
    if len(prefix_ids) >= pool_limit:
        return prefix_ids, None

    suffix_ids, suffix_scores = collect_pool_suffix(
        view, prefix_ids, target=target, excluded_ids=excluded_ids
    )
    if not suffix_ids:
        return prefix_ids, None

    if pool_selector is not None:
        return pool_selector(
            prefix_ids=prefix_ids,
            suffix_ids=suffix_ids,
            suffix_scores=suffix_scores,
            view=view,
            pool_limit=pool_limit,
        )

    needed = pool_limit - len(prefix_ids)
    chosen = heapq.nsmallest(needed, suffix_ids, key=lambda sid: (-suffix_scores[sid], sid))
    return [*prefix_ids, *chosen], None


def finalize_deterministic_candidates(
    frag: Frag,
    *,
    ctx: EvalContext,
    query: str,
    route: str,
    target: tuple[str, ...],
    limit: int,
    pool_margin: object = UNSET,
    expansion_margin: object = UNSET,
    rerank_pool_limit: object = UNSET,
    enable_candidate_expansion: bool = True,
    project: str = "",
    vocabulary: Sequence[tuple[str, int]] = (),
    judge: bool = False,
    progress: Progress | None = None,
    materialize_rerank_pool: bool = False,
    build_pool: bool = True,
    pipeline_version: str = DEFAULT_PIPELINE_VERSION,
    pool_strategy: str = DEFAULT_POOL_STRATEGY,
    excluded_ids: frozenset[int] = frozenset(),
    pool_selector: Callable[..., tuple[list[int], Mapping[str, object] | None]] | None = None,
) -> DeterministicStageBundle:
    """Expand, select and backfill once. Skip pool sorting for static online queries."""
    if pipeline_version not in PIPELINE_VERSIONS:
        raise ValueError(
            f"pipeline_version must be one of {PIPELINE_VERSIONS}, got {pipeline_version!r}"
        )
    budgets = resolve_candidate_budgets(
        limit,
        expansion_margin=expansion_margin,
        rerank_pool_limit=rerank_pool_limit,
        pool_margin=pool_margin,
    )
    _ = pool_strategy  # Validated by caller; offline experiments inject pool_selector.

    # Guard against any excluded IDs slipping through pre-built fragments.
    working_frag = (
        frag.induced(sid for sid in frag.nodes if sid not in excluded_ids)
        if excluded_ids and frag
        else frag
    )

    expanded: ExpandedPool | None = None
    expansion_config = ExpansionConfig(pool_margin=budgets.expansion_margin)
    # Keep lexical as the unmodified baseline floor: skip both Stage 1 expansion
    # and Stage 2 static/LLM reranking so it follows the original search flow.
    if (
        enable_candidate_expansion
        and route != "lexical"
        and budgets.limit > 0
        and len(working_frag)
    ):
        expanded = expand_candidates(
            working_frag,
            ctx,
            limit=budgets.limit,
            target=target,
            config=expansion_config,
            excluded_ids=excluded_ids,
        )
    if budgets.limit == 0:
        hits: list[Hit] = []
    elif expanded is not None and (expanded.rollup_added_ids or expanded.cluster_added_ids):
        selected_ids = protected_static_select(
            expanded,
            ctx,
            limit=budgets.limit,
            target=target,
            config=expansion_config,
        )
        hits = _materialise_ordered(
            expanded.frag,
            selected_ids,
            ctx=ctx,
            target=target,
            score_overrides=expanded.addition_scores,
            base_scores=expanded.base_scores,
        )
    else:
        hits = _rank(working_frag, budgets.limit, ctx=ctx, target=target)

    # Fill a starved codegen/ultra-codegen pool (< limit) before optional
    # Stage 2B rerank so the reranker can both promote recovered backfill hits
    # and prune backfill noise. Non-starved pools (len(hits) >= limit) skip
    # lexical work inside _backfill_codegen with attempted=False.
    static_hits = tuple(hits)
    backfill_notes: list[str] = []
    supplementation: CodegenSupplementation | None = None
    if route in CODEGEN_ROUTES and budgets.limit > 0:
        hits, supplementation, backfill_notes = _backfill_codegen(
            hits,
            query,
            ctx,
            project=project,
            vocabulary=vocabulary,
            target=target,
            limit=budgets.limit,
            judge=judge,
            progress=progress,
            excluded_ids=excluded_ids,
        )
    elif route in CODEGEN_ROUTES and budgets.limit == 0:
        supplementation = CodegenSupplementation((), attempted=False)

    effective_excluded = (
        excluded_ids | frozenset(supplementation.rejected_symbol_ids)
        if supplementation is not None and supplementation.rejected_symbol_ids
        else excluded_ids
    )
    final_hits = tuple(hits)
    backfill_ids = (
        frozenset(supplementation.supplemented_symbol_ids)
        if supplementation is not None
        else frozenset()
    )

    ids: tuple[int, ...] = ()
    entries: tuple[RerankPoolEntry, ...] = ()
    candidate_view: CandidatePoolView | None = None
    pool_diagnostics: Mapping[str, object] | None = None
    if (
        route != "lexical"
        and budgets.limit > 0
        and final_hits
        and (build_pool or materialize_rerank_pool)
    ):
        if pipeline_version == "v1":
            pool_frag = expanded.frag if expanded is not None else working_frag
            ids = tuple(
                _build_rerank_pool_ids(
                    final_hits,
                    pool_frag,
                    expanded,
                    ctx=ctx,
                    target=target,
                    pool_limit=budgets.rerank_pool_limit,
                )
            )
            if materialize_rerank_pool:
                pool_hits = _materialise_ordered(
                    pool_frag,
                    ids,
                    ctx=ctx,
                    target=target,
                    score_overrides=expanded.addition_scores if expanded else None,
                    base_scores=expanded.base_scores if expanded else None,
                    fallback_hits={h.symbol_id: h for h in final_hits},
                )
                entries = tuple(
                    RerankPoolEntry(
                        h.rank,
                        h.symbol_id,
                        _candidate_source(h.symbol_id, expanded, backfill_ids),
                        h,
                        sources=(_candidate_source(h.symbol_id, expanded, backfill_ids),),
                        raw_score=h.score,
                    )
                    for h in pool_hits
                )
        else:
            candidate_view = CandidatePoolView(
                enforced_frag=working_frag,
                expanded=expanded,
                static_hits=final_hits,
                backfill_ids=backfill_ids,
                ctx=ctx,
                target=target,
            )
            ordered, pool_diagnostics = _build_v2_rerank_pool_ids(
                final_hits,
                candidate_view,
                target=target,
                pool_limit=budgets.rerank_pool_limit,
                excluded_ids=effective_excluded,
                pool_selector=pool_selector,
            )
            ids = tuple(ordered)
            if materialize_rerank_pool:
                pool_hits = candidate_view.materialise_ordered(ids)
                entries = tuple(
                    RerankPoolEntry(
                        h.rank,
                        h.symbol_id,
                        candidate_view.primary_source(h.symbol_id),
                        h,
                        sources=candidate_view.sources(h.symbol_id),
                        raw_score=candidate_view.raw_score(h.symbol_id),
                    )
                    for h in pool_hits
                )
    return DeterministicStageBundle(
        target,
        working_frag,
        expanded,
        static_hits,
        final_hits,
        supplementation,
        ids,
        entries,
        tuple(backfill_notes),
        candidate_view=candidate_view,
        excluded_ids=effective_excluded,
        pool_diagnostics=pool_diagnostics,
    )


def _rerank_snippets(
    query: str,
    *,
    static_hits: Sequence[Hit],
    frag: Frag,
    expanded: ExpandedPool | None,
    ctx: EvalContext,
    target: tuple[str, ...],
    llm: Any,
    limit: int,
    pool_limit: int,
    min_keep: int,
    ordered_ids: Sequence[int] | None = None,
    backfill_ids: frozenset[int] = frozenset(),
    source_root: Path | None,
    progress: Progress | None,
    candidate_view: CandidatePoolView | None = None,
) -> tuple[list[Hit], dict[str, object], list[str]]:
    """Run Stage 2B listwise LLM snippet reranking with safe static fallback."""
    from codesense.llm.rerank import RerankCandidate, SnippetReranker
    from codesense.source.snippets import SnippetReader

    started = time.perf_counter()
    _notify(progress, "rerank.start", pool_limit=pool_limit)
    if ordered_ids is None:
        ordered_ids = _build_rerank_pool_ids(
            static_hits, frag, expanded, ctx=ctx, target=target, pool_limit=pool_limit
        )

    reader = SnippetReader(source_root)
    static_by_id = {hit.symbol_id: hit for hit in static_hits}
    if candidate_view is not None:
        candidate_view.ensure_elements(ordered_ids)
        extra_elements: dict[int, Element] = {}
    else:
        # Batch-fetch Element metadata for pre-rerank backfilled symbols absent from frag.
        missing_ids = [sid for sid in ordered_ids if sid not in frag.nodes]
        extra_elements = ctx.symbols.get_many(missing_ids) if missing_ids else {}
    candidates: list[RerankCandidate] = []
    for index, sid in enumerate(ordered_ids, 1):
        element = (
            candidate_view.element(sid)
            if candidate_view is not None
            else (frag.nodes.get(sid) or extra_elements.get(sid))
        )
        if element is None:
            continue
        start_line = element.span[0] if element.span else 0
        end_line = element.span[1] if element.span else start_line
        if candidate_view is not None:
            source = candidate_view.primary_source(sid)
            evidence = candidate_view.why(sid)
        else:
            source = _candidate_source(sid, expanded, backfill_ids)
            if source == "backfill":
                evidence = static_by_id[sid].why if sid in static_by_id else ""
            else:
                evidence = _why(frag, sid)
        candidates.append(
            RerankCandidate(
                candidate_id=index,
                symbol_id=sid,
                static_rank=index,
                kind=element.kind,
                name=element.name,
                file=element.file,
                line=start_line,
                end_line=end_line,
                source=source,
                evidence=evidence,
                snippet=reader.read(
                    element.file,
                    start_line,
                    end_line,
                    signature=element.signature,
                    doc=element.doc,
                ),
            )
        )

    effective_min_keep = min(min_keep, limit, len(static_hits))
    input_files = {candidate.file for candidate in candidates if candidate.file}

    def audit(rows, selections=(), topped_up_count=0):
        """Keep LLM tiers distinct from count-only static supplementation."""
        output_files = {hit.file for hit in rows if hit.file}
        returned = {hit.symbol_id for hit in rows}
        kept_selections = [sel for sel in selections if sel.symbol_id in returned]
        tiers = {"high": 0, "medium": 0, "low": 0}
        for selection in kept_selections:
            tiers[selection.relevance] += 1
        return {
            "llm_selected_count": len(kept_selections),
            "topped_up_count": topped_up_count,
            "min_keep": effective_min_keep,
            "tier_counts": tiers,
            "input_file_count": len(input_files),
            "output_file_count": len(output_files),
            "kept_files": sorted(output_files),
            "dropped_files": sorted(input_files - output_files),
        }

    outcome = SnippetReranker(llm).rerank(query, candidates, limit=limit)
    elapsed = time.perf_counter() - started
    if outcome.status != "completed" or not outcome.selections:
        record: dict[str, object] = {
            "enabled": True,
            "status": outcome.status,
            "elapsed": elapsed,
            "input_candidates": len(candidates),
            "output_count": len(static_hits),
            "dropped_count": 0,
            "error": outcome.error,
            **audit(static_hits),
        }
        _notify(progress, "rerank.fallback", reason=outcome.error or outcome.status)
        return (
            list(static_hits),
            record,
            [f"snippet rerank fell back to static ranking ({outcome.error or outcome.status})"],
        )

    # Apply minimum safety floor so overly aggressive pruning cannot collapse recall.
    llm_selections = list(outcome.selections[:limit])
    selected_ids = [sel.symbol_id for sel in llm_selections]
    reasons = {sel.symbol_id: f"rerank:{sel.relevance}:{sel.reason}" for sel in llm_selections}
    topped_up_count = 0
    status = "completed"
    if len(selected_ids) < effective_min_keep:
        picked = set(selected_ids)
        for hit in static_hits:
            if len(selected_ids) >= effective_min_keep:
                break
            if hit.symbol_id not in picked:
                selected_ids.append(hit.symbol_id)
                picked.add(hit.symbol_id)
                topped_up_count += 1
        status = "completed_topped_up"

    if candidate_view is not None:
        reranked_hits = candidate_view.materialise_ordered(selected_ids)
    else:
        reranked_hits = _materialise_ordered(
            frag,
            selected_ids,
            ctx=ctx,
            target=target,
            score_overrides=expanded.addition_scores if expanded is not None else None,
            base_scores=expanded.base_scores if expanded is not None else None,
            fallback_hits=static_by_id,
        )
    annotated: list[Hit] = []
    for hit in reranked_hits:
        note = reasons.get(hit.symbol_id)
        if note:
            why = f"{note} | {hit.why}" if hit.why else note
            annotated.append(replace(hit, why=why))
        else:
            annotated.append(hit)

    dropped = max(0, len(candidates) - len(annotated))
    record = {
        "enabled": True,
        "status": status,
        "elapsed": elapsed,
        "input_candidates": len(candidates),
        "output_count": len(annotated),
        "dropped_count": dropped,
        "error": None,
        **audit(annotated, llm_selections, topped_up_count),
    }
    _notify(
        progress,
        "rerank.done",
        status=status,
        input_candidates=len(candidates),
        output_count=len(annotated),
        elapsed=elapsed,
    )
    return (
        annotated,
        record,
        [f"snippet rerank ({status}): {len(annotated)}/{len(candidates)} kept in {elapsed:.2f}s"],
    )


def _rank(
    frag: Frag, limit: int, *, ctx: EvalContext | None = None, target: tuple[str, ...] = ()
) -> list[Hit]:
    options = _ranking_options(ctx, target)
    scores = {sid: rank_score(frag, sid, **options) for sid in frag.nodes}
    ordered = sorted(frag.nodes, key=lambda s: (-scores[s], s))
    found: list[Hit] = []
    for rank, symbol_id in enumerate(ordered[:limit], 1):
        element = frag.nodes[symbol_id]
        found.append(
            Hit(
                rank=rank,
                symbol_id=symbol_id,
                name=element.name,
                kind=element.kind,
                file=element.file,
                line=element.span[0] if element.span else 0,
                score=round(scores[symbol_id], 4),
                why=_why(frag, symbol_id),
                container=element.container,
                qualified_name=element.qualified_name,
                language=element.language,
                parse_status=element.parse_status,
            )
        )
    return found


def _why_from_evidence(element: Element | None, evidence: Evidence) -> str:
    """Format the strongest few pieces of evidence without requiring a single Frag."""
    # Skip the summary hit: it repeats the unit's total, which is already the
    # score column, and would push out the detail that explains it.
    detailed = [h for h in evidence.unit_hits if h.signal != Evidence.COMBINED]
    parts = [f"{h.detail}@{h.field}" for h in sorted(detailed, key=lambda h: -h.score)[:3]]
    parts += [f"{v.label}:{v.reason}" for v in evidence.verdicts[:1]]
    if element is not None and element.parse_status == "recovered":
        parts.append("recovered parse")
    return ", ".join(parts)


def _why(frag: Frag, symbol_id: int) -> str:
    """The strongest few pieces of evidence, as text.

    Truncated deliberately: a symbol matched by 25 terms would otherwise
    produce a line nobody reads.
    """
    return _why_from_evidence(frag.nodes.get(symbol_id), frag.evidence_for(symbol_id))


@dataclass(frozen=True, slots=True)
class _IntentFallbackDecision:
    trigger: bool
    reason: str


def _intent_fallback_decision(
    frag: Frag,
    limit: int,
    policy: IntentFallbackPolicy,
    *,
    ctx: EvalContext | None = None,
    target: tuple[str, ...] = (),
) -> _IntentFallbackDecision:
    """Use relative tail scores because aggregate QL scores are not probabilities."""
    if len(frag) <= policy.min_candidates:
        return _IntentFallbackDecision(
            False,
            f"candidate count {len(frag)} <= {policy.min_candidates}",
        )
    window_size = min(max(limit, 0), len(frag))
    if window_size < policy.tail_size:
        return _IntentFallbackDecision(
            False,
            f"return window {window_size} < tail size {policy.tail_size}",
        )

    options = _ranking_options(ctx, target)
    window = top(frag, window_size, **options)
    scores = {sid: rank_score(window, sid, **options) for sid in window.nodes}
    ordered = sorted(window.nodes, key=lambda sid: (-scores[sid], sid))
    highest = scores[ordered[0]]
    tail_scores = [scores[symbol_id] for symbol_id in ordered[-policy.tail_size :]]
    ratios = [score / highest if highest > 0.0 else 0.0 for score in tail_scores]
    rendered = ",".join(f"{ratio:.3f}" for ratio in ratios)
    if all(ratio < policy.max_tail_ratio for ratio in ratios):
        return _IntentFallbackDecision(
            True,
            f"low-score tail ratios [{rendered}] < {policy.max_tail_ratio:.3f}",
        )
    return _IntentFallbackDecision(
        False,
        f"tail ratios [{rendered}] are not all below {policy.max_tail_ratio:.3f}",
    )


def _judge(
    frag: Frag,
    query: str,
    ctx: EvalContext,
    notes: list[str],
    *,
    reason: str,
    max_items: int,
    ranking_ctx: EvalContext | None = None,
    target: tuple[str, ...] = (),
) -> tuple[Frag, list[str], frozenset[int], dict[str, object]]:
    """Judge a bounded head while retaining unjudged tail and recording rejections."""
    before_count = len(frag)
    narrowed = top(frag, max_items, **_ranking_options(ranking_ctx, target))
    judged = intent(narrowed, query, ctx, max_items=max_items)
    rejected_ids = frozenset(narrowed.nodes.keys() - judged.nodes.keys())
    untouched = frag.induced(
        symbol_id for symbol_id in frag.nodes if symbol_id not in narrowed.nodes
    )
    combined = judged | untouched
    stats: dict[str, object] = {
        "triggered": True,
        "reason": reason,
        "before_count": before_count,
        "submitted_count": len(narrowed),
        "after_count": len(combined),
        "rejected_count": len(rejected_ids),
    }
    return (
        combined,
        [
            *notes,
            f"intent fallback ({reason}) judged {len(narrowed)} candidates, kept {len(combined)}",
        ],
        rejected_ids,
        stats,
    )


def _namespace(
    ctx: EvalContext,
    judge: bool = False,
    progress: Progress | None = None,
    operator_trace: list[dict[str, object]] | None = None,
    *,
    target: tuple[str, ...] | None = None,
    top_calls: list[tuple[Frag, int, int, int]] | None = None,
) -> dict[str, Any]:
    """What a generated script may reach.

    `intent` is stubbed out unless judging is on, so a script that calls it
    does not silently spend money during an ordinary search.
    """
    auto_names: dict[str, int] = {}
    ranking_options = _ranking_options(ctx, target)

    def script_score(frag: Frag, symbol_id: int, by: str | None = None) -> float:
        """Preserve positional by calls while reading the shared ranking policy."""
        return rank_score(frag, symbol_id, by=by, **ranking_options)

    @wraps(match)
    def script_match(*args: object, **kwargs: object) -> Frag:
        bound = inspect.signature(match).bind(*args, **kwargs)
        if not bound.arguments.get("name"):
            terms = _match_terms(bound.arguments["terms"])
            base = _match_name(terms)
            count = auto_names.get(base, 0) + 1
            auto_names[base] = count
            bound.arguments["terms"] = terms
            bound.arguments["name"] = base if count == 1 else f"{base}#{count}"
        return match(*bound.args, **bound.kwargs)

    bound_top = partial(top, **ranking_options)
    if top_calls is not None:
        top_sig = inspect.signature(bound_top)

        @wraps(bound_top)
        def script_top(*args: object, **kwargs: object) -> Frag:
            bound = top_sig.bind(*args, **kwargs)
            in_frag = bound.arguments["frag"]
            n_arg = bound.arguments["n"]
            result = bound_top(*args, **kwargs)
            if isinstance(in_frag, Frag) and isinstance(result, Frag):
                top_calls.append((result, len(in_frag), len(result), int(n_arg)))
            return result

        top_op: Any = script_top
    else:
        top_op = bound_top

    namespace = {
        "ctx": ctx,
        "eval_unit": eval_unit,
        "boost": boost,
        "cohere": cohere,
        "match": script_match,
        "hop": hop,
        "reach": reach,
        "project": project_frag,
        "degree": degree,
        "only": only,
        "top": top_op,
        "score_of": script_score,
        "intent": intent if judge else _disabled_intent,
        "QueryUnit": QueryUnit,
        "Term": Term,
        "LexicalSatisfier": LexicalSatisfier,
        "AnnotationSatisfier": AnnotationSatisfier,
        "ModifierSatisfier": ModifierSatisfier,
    }
    for name in ("eval_unit", "match", "hop", "reach", "project", "degree", "intent", "cohere"):
        namespace[name] = _bind_context(namespace[name], ctx)
    for name in (
        "eval_unit",
        "match",
        "hop",
        "reach",
        "project",
        "degree",
        "only",
        "top",
        "intent",
        "boost",
        "cohere",
    ):
        namespace[name] = _traced_operator(name, namespace[name], progress, operator_trace)
    return namespace


@wraps(intent)
def _disabled_intent(frag: Frag, *args: object, **kwargs: object) -> Frag:
    """No spend when judging is disabled; publish the real operator signature."""
    return frag


def _bind_context(operator: Any, ctx: EvalContext) -> Any:
    """Inject missing ctx while allowing explicit positional/keyword overrides."""
    signature = inspect.signature(operator)
    optional = signature.replace(
        parameters=[
            p.replace(default=ctx) if p.name == "ctx" else p for p in signature.parameters.values()
        ]
    )

    @wraps(operator)
    def bound(*args: object, **kwargs: object) -> object:
        arguments = optional.bind(*args, **kwargs)
        if "ctx" not in arguments.arguments:
            arguments.arguments["ctx"] = ctx
        return operator(*arguments.args, **arguments.kwargs)

    bound.__signature__ = optional
    return bound


def _traced_operator(
    name: str,
    operator: Any,
    progress: Progress | None,
    operator_trace: list[dict[str, object]] | None = None,
) -> Any:
    """Wrap generated-script operators without tracing hot per-symbol helpers."""
    if progress is None and operator_trace is None:
        return operator

    @wraps(operator)
    def traced(*args: object, **kwargs: object) -> object:
        inputs = [len(value) for value in (*args, *kwargs.values()) if isinstance(value, Frag)]
        record = None
        if operator_trace is not None and len(operator_trace) < 20:
            record = {"name": name, "inputs": inputs}
            operator_trace.append(record)
        _notify(progress, "operator.start", name=name, inputs=inputs or "none")
        started = time.perf_counter()
        try:
            result = operator(*args, **kwargs)
        except Exception as exc:
            if record is not None:
                record["error"] = f"{type(exc).__name__}: {exc}"
            _notify(
                progress,
                "operator.failed",
                name=name,
                error=f"{type(exc).__name__}: {exc}",
                elapsed=time.perf_counter() - started,
            )
            raise
        if record is not None:
            record["actual"] = len(result) if isinstance(result, Frag) else type(result).__name__
        _notify(
            progress,
            "operator.done",
            name=name,
            actual=len(result) if isinstance(result, Frag) else type(result).__name__,
            elapsed=time.perf_counter() - started,
        )
        return result

    return traced


def _codegen(
    query: str,
    ctx: EvalContext,
    project: str,
    _vocabulary: Sequence[tuple[str, int]],
    llm: Any,
    target: tuple[str, ...] | None,
    _target_was_explicit: bool,
    judge: bool,
    _limit: int,
    progress: Progress | None,
    *,
    max_repairs: int = 1,
    understanding: QueryUnderstandingResult | None = None,
    brief: RetrievalBrief | None = None,
    probe: ProbeReport | None = None,
    candidate_limit: int | None = None,
    pipeline_version: str = DEFAULT_PIPELINE_VERSION,
    trailing_top_out: dict[str, object] | None = None,
) -> tuple[Frag, str, list[str], tuple[str, ...] | None]:
    """Share one repair budget, with at most one runtime retry and no paid replays."""
    from codesense.llm import ScriptGenerator
    from codesense.ql import ScriptError, run_script
    from codesense.ql.script import normalize_script_contracts, validate_script

    effective_candidate_limit = (
        candidate_limit if candidate_limit is not None else max(CODEGEN_CANDIDATE_LIMIT, _limit)
    )
    _notify(progress, "codegen.generate.start", symbols=ctx.symbols.count())
    generated_started = time.perf_counter()
    generator = ScriptGenerator(llm)
    project_name = project or "the project"
    symbols = ctx.symbols.count()
    edges = _edge_estimate(ctx)
    generation_context: dict[str, Any] = (
        {"understanding": understanding} if understanding is not None else {}
    )
    if brief is not None:
        generation_context.update(brief=brief, probe=probe)
    if ctx.languages:
        generation_context["languages"] = ctx.languages
    if pipeline_version == "v1" and effective_candidate_limit != CODEGEN_CANDIDATE_LIMIT:
        generation_context["candidate_limit"] = effective_candidate_limit
    source = generator.generate(
        query,
        project_name,
        symbols=symbols,
        edges=edges,
        judge_enabled=judge,
        **generation_context,
    )
    attempts = 1
    if not source:
        raise RuntimeError("codegen attempts=1: the model returned no script")
    _notify(
        progress,
        "codegen.generate.done",
        lines=source.count("\n") + 1,
        elapsed=time.perf_counter() - generated_started,
    )
    prior_errors: list[str] = []
    runtime_repaired = False
    top_calls: list[tuple[Frag, int, int, int]] = []
    while True:
        operator_trace: list[dict[str, object]] = []
        top_calls = []
        # A new namespace resets script-local auto names and trace state for
        # every candidate version; static validation always precedes execution.
        namespace = _namespace(
            ctx,
            judge=judge,
            progress=progress,
            operator_trace=operator_trace,
            target=target,
            top_calls=top_calls if trailing_top_out is not None else None,
        )
        # Repair the narrow, deterministic singleton-tuple shape before
        # signature validation. This cannot trigger operators or paid intent.
        source = normalize_script_contracts(source)
        _notify(progress, "codegen.validate.start", attempt=attempts)
        failure = None
        stage = "static validation"
        try:
            validate_script(source, namespace)
        except ScriptError as exc:
            failure = exc
        else:
            _notify(progress, "codegen.validate.done", attempt=attempts)
            stage = "runtime"
            _notify(progress, "codegen.execute.start", attempt=attempts)
            executed_started = time.perf_counter()
            try:
                answer = run_script(source, namespace)
                if not isinstance(answer, Frag):
                    raise ScriptError(f"the script produced a {type(answer).__name__}, not a Frag")
                if not answer:
                    raise ScriptError("generated script returned an empty Frag")
            except ScriptError as exc:
                failure = exc
            else:
                _notify(
                    progress,
                    "codegen.execute.done",
                    candidates=len(answer),
                    elapsed=time.perf_counter() - executed_started,
                )
                break
        diagnostic = f"{stage} ({failure.kind}): {failure}"
        if stage == "runtime":
            rendered = [
                f"{i}. {item['name']} inputs={item['inputs']} "
                + (f"error={item['error']}" if "error" in item else f"actual={item['actual']}")
                for i, item in enumerate(operator_trace, 1)
            ]
            diagnostic += "\nObserved operator calls (first 20):\n" + (
                "\n".join(rendered) or "none"
            )
        prior_errors.append(diagnostic)
        event = (
            "codegen.validate.failed" if stage == "static validation" else "codegen.execute.failed"
        )
        _notify(progress, event, attempt=attempts, reason=diagnostic)
        if attempts > max_repairs or (
            stage == "runtime" and (judge or failure.kind == "budget" or runtime_repaired)
        ):
            raise _CodegenFailure(
                f"codegen attempts={attempts}: {stage} failed: {diagnostic}",
                source=source,
                diagnostics=prior_errors,
            ) from failure
        runtime_repaired |= stage == "runtime"
        previous_source = source
        attempts += 1
        _notify(progress, "codegen.repair.start", attempt=attempts, failure_stage=stage)
        try:
            source = generator.repair(
                query,
                project_name,
                previous_source,
                diagnostic,
                symbols=symbols,
                edges=edges,
                judge_enabled=judge,
                **generation_context,
            )
        except Exception as repair_exc:
            repair_diagnostic = f"repair failed: {type(repair_exc).__name__}: {repair_exc}"
            raise _CodegenFailure(
                f"codegen attempts={attempts}: {repair_diagnostic}",
                source=previous_source,
                diagnostics=(*prior_errors, repair_diagnostic),
            ) from repair_exc
        if not source:
            repair_diagnostic = f"repair returned no script after {diagnostic}"
            raise _CodegenFailure(
                f"codegen attempts={attempts}: {repair_diagnostic}",
                source=previous_source,
                diagnostics=(*prior_errors, repair_diagnostic),
            ) from failure
        _notify(progress, "codegen.repair.done", attempt=attempts, lines=source.count("\n") + 1)
    returned_target = target if target is not None else _returned_target(answer)
    if trailing_top_out is not None:
        matched_top = next(
            (
                (in_len, out_len, n_arg)
                for res, in_len, out_len, n_arg in reversed(top_calls)
                if res is answer
            ),
            None,
        )
        if matched_top is not None:
            trailing_top_out.update(
                detected=True,
                limit_arg=matched_top[2],
                input_count=matched_top[0],
                output_count=matched_top[1],
            )
        else:
            trailing_top_out.update(detected=False, output_count=len(answer))
    # V2 keeps the script's returned candidate set intact (S1b is pass-through);
    # V1 retains the historical secondary top() cap before target enforcement.
    output_frag = (
        top(answer, effective_candidate_limit, **_ranking_options(ctx, returned_target))
        if pipeline_version == "v1"
        else answer
    )
    return (
        output_frag,
        source,
        [
            f"{source.count(chr(10)) + 1}-line generated script; codegen attempts={attempts}",
            *(
                f"repaired {'static' if error.startswith('static') else 'runtime'} error: {error}"
                for error in prior_errors
            ),
        ],
        returned_target,
    )


def _to_probe_input(query: str, brief: RetrievalBrief, target: tuple[str, ...]) -> ProbeInput:
    """Cross the LLM/QL boundary with standard-library-only contracts."""
    return ProbeInput(
        query,
        tuple(
            ProbeConcept(
                concept.name,
                concept.role.value,
                tuple(ProbeTerm(t.value, t.weight, t.source.value) for t in concept.terms),
            )
            for concept in brief.concepts
        ),
        target,
    )


def _extract_retrieval_brief(
    query: str,
    project: str,
    vocabulary: Sequence[tuple[str, int]],
    llm: Any,
    progress: Progress | None,
    *,
    languages: Sequence[str] = (),
    precomputed: RetrievalBrief | None = None,
) -> tuple[RetrievalBrief | None, dict[str, object]]:
    """Keep extraction, probing and model-generation failures independently auditable."""
    from codesense.llm import RetrievalBriefExtractor

    started = time.perf_counter()
    _notify(progress, "ultra-codegen.brief.start", precomputed=precomputed is not None)
    error = None
    brief = precomputed
    attempts = 0
    repair_diagnostics: list[str] = []
    try:
        if brief is None:
            language_options = {"languages": languages} if languages else {}
            extractor = RetrievalBriefExtractor(llm)
            brief = extractor.extract(
                query,
                project or "the project",
                list(vocabulary[:VOCAB_FOR_PROMPT]),
                **language_options,
            )
            attempts = extractor.last_attempts
            repair_diagnostics = list(extractor.last_repair_diagnostics)
            if brief is None:
                error = extractor.last_error or "retrieval brief returned no usable result"
    except Exception as exc:  # noqa: BLE001 -- optional stage cannot break ordinary codegen
        brief, error = None, f"{type(exc).__name__}: {exc}"
    elapsed = 0.0 if precomputed is not None else time.perf_counter() - started
    record = {
        "schema": "retrieval_brief:1",
        "status": "completed" if brief is not None else "failed",
        "elapsed": elapsed,
        "brief_attempts": attempts,
        "brief_repair_diagnostics": repair_diagnostics,
        "result": brief.model_dump(mode="json") if brief is not None else None,
        "probe_status": "skipped",
        "probe_elapsed": 0.0,
        "probe_truncated": False,
        "probe_error": None,
        "probe": None,
        "error": error,
        "source": "precomputed" if precomputed is not None else "model",
    }
    _notify(progress, "ultra-codegen.brief.done", status=record["status"], elapsed=elapsed)
    return brief, record


def _understand_query(
    query: str,
    project: str,
    vocabulary: Sequence[tuple[str, int]],
    llm: Any,
    progress: Progress | None,
    *,
    route: str,
    languages: Sequence[str] = (),
) -> tuple[QueryUnderstandingResult | None, dict[str, object]]:
    """Share bounded semantic extraction, not the planned route's execution."""
    from codesense.llm import QueryUnderstanding

    vocab = list(vocabulary[:VOCAB_FOR_PROMPT])
    _notify(progress, f"{route}.understand.start", vocabulary=len(vocab))
    started = time.perf_counter()
    language_options = {"languages": languages} if languages else {}
    understood = QueryUnderstanding(llm).understand(
        query, project or "the project", vocab, **language_options
    )
    elapsed = time.perf_counter() - started
    error = None if understood is not None else "query understanding returned no usable result"
    record = {
        "status": "completed" if understood is not None else "failed",
        "elapsed": elapsed,
        "result": understood.model_dump(mode="json") if understood is not None else None,
        "error": error,
    }
    if understood is not None:
        _notify(
            progress,
            f"{route}.understand.done",
            terms=sum(len(unit.terms) for unit in understood.units),
            relations=len(understood.relations),
            elapsed=elapsed,
        )
    else:
        _notify(progress, f"{route}.understand.failed", reason=error, elapsed=elapsed)
    return understood, record


def _planned(
    query: str,
    ctx: EvalContext,
    project: str,
    vocabulary: Sequence[tuple[str, int]],
    llm: Any,
    target: tuple[str, ...] | None,
    target_was_explicit: bool,
    judge: bool,
    limit: int,
    progress: Progress | None,
) -> tuple[Frag, str, list[str], tuple[str, ...] | None, dict[str, object]]:
    """Model proposes, statistics validate, the planner orders."""
    from codesense.llm import EndpointKind
    from codesense.ql.compile import ResultRelation, build_spec, plan, to_script
    from codesense.ql.term_resolution import TermResolver

    started = time.perf_counter()
    try:
        understood, understanding_record = _understand_query(
            query, project, vocabulary, llm, progress, route="planned", languages=ctx.languages
        )
    except Exception as exc:
        record = {
            "status": "failed",
            "elapsed": time.perf_counter() - started,
            "result": None,
            "error": f"{type(exc).__name__}: {exc}",
        }
        raise _PlannedFailure(target, exc, record) from exc
    if understood is None:
        raise _PlannedFailure(
            target, RuntimeError("the model could not interpret the query"), understanding_record
        )
    # Structured output always makes this decision explicitly. An empty list
    # suppresses the weaker query-text heuristic unless the caller overrides it.
    route_target = _resolve_understanding_target(
        query, understood, understanding_record, target if target_was_explicit else None
    )
    try:
        terms = tuple(
            Term(
                value=item.value,
                source=item.source.value,
                weight=item.weight,
                reason=item.reason,
            )
            for unit in understood.units
            for item in unit.terms
        )
        groups = {unit.name: [item.value for item in unit.terms] for unit in understood.units}
        relations: list[tuple[str, str, tuple[str, ...]]] = []
        result_relation: ResultRelation | None = None
        for relation in understood.relations:
            edges = tuple(edge.value for edge in relation.edges)
            if relation.source.kind is EndpointKind.RESULT:
                assert relation.target.unit is not None
                result_relation = ResultRelation(relation.target.unit, "source", edges)
            elif relation.target.kind is EndpointKind.RESULT:
                assert relation.source.unit is not None
                result_relation = ResultRelation(relation.source.unit, "target", edges)
            else:
                assert relation.source.unit is not None and relation.target.unit is not None
                relations.append((relation.source.unit, relation.target.unit, edges))

        # This is the route-local judgement. The shared pipeline may later
        # apply its conditional fallback to a low-confidence final target.
        # Disabling it here keeps judge=False from invoking the model.
        concept = understood.criterion if judge else ""
        _notify(progress, "planned.spec.start", target=route_target or "default")
        planned_started = time.perf_counter()
        resolver = TermResolver(ctx)
        spec, validation_notes = build_spec(
            query,
            terms,
            ctx,
            concept=concept,
            annotations=understood.annotations,
            groups=groups,
            relations=relations,
            result_relation=result_relation,
            target=route_target,
            limit=limit,
            resolver=resolver,
        )
        execution = plan(spec, ctx, resolver=resolver)
        _notify(
            progress,
            "planned.plan.ready",
            steps=len(execution.steps),
            elapsed=time.perf_counter() - planned_started,
        )
        _notify(progress, "planned.execute.start", steps=len(execution.steps))
        executed_started = time.perf_counter()
        state = execution.run(ctx, progress=progress)
        _notify(
            progress,
            "planned.execute.done",
            candidates=len(state.current),
            elapsed=time.perf_counter() - executed_started,
        )
        return (
            state.current,
            to_script(execution, spec),
            [*validation_notes, *execution.reasoning],
            route_target,
            understanding_record,
        )
    except Exception as exc:
        raise _PlannedFailure(route_target, exc, understanding_record) from exc


def _lexical(
    query: str,
    ctx: EvalContext,
    project: str,
    vocabulary: Sequence[tuple[str, int]],
    llm: Any,
    target: tuple[str, ...] | None,
    _target_was_explicit: bool,
    _judge: bool,
    _limit: int,
    progress: Progress | None,
) -> tuple[Frag, str, list[str], tuple[str, ...]]:
    """The query's own words, grounded through the expansion table.

    No model, so nothing translates `backpressure` into `watermark`. What it
    does get is the abbreviation and vector grounding built at index time,
    which is exactly what that table is for.

    Graph proximity still applies. It needs no model and no relation stated in
    the query -- what sits structurally near a strong hit is more likely to be
    relevant, on every query.
    """
    effective_target = target if target is not None else _query_target(query)
    words = _query_terms(query, ctx)
    _notify(progress, "lexical.terms", terms=words, target=effective_target or "default")
    if not words:
        return (
            Frag(),
            "",
            ["no word in the query appears in this project's vocabulary"],
            effective_target,
        )
    unit = QueryUnit(
        "query",
        concept=query,
        satisfiers=(LexicalSatisfier(terms=tuple(Term(w) for w in words), weight=0.5),),
    )
    _notify(progress, "operator.start", name="eval_unit", inputs="query")
    evaluated_started = time.perf_counter()
    frag = eval_unit(unit, ctx)
    _notify(
        progress,
        "operator.done",
        name="eval_unit",
        actual=len(frag),
        elapsed=time.perf_counter() - evaluated_started,
    )
    if not len(frag):
        return frag, "", [f"no hits for {', '.join(words)}"], effective_target
    _notify(progress, "operator.start", name="cohere", candidates=len(frag))
    coherence_started = time.perf_counter()
    frag = _cohere(frag, ctx, progress=progress)
    _notify(
        progress,
        "operator.done",
        name="cohere",
        actual=len(frag),
        elapsed=time.perf_counter() - coherence_started,
    )
    return frag, "", [f"matched on {', '.join(words)}"], effective_target


def _query_terms(query: str, ctx: EvalContext) -> list[str]:
    """Words from the query that the index or the expansion table can reach.

    A word is kept when the project uses it **or** when grounding maps it onto
    something the project uses. Dropping the rest keeps the unit from carrying
    terms that can only ever contribute zero.
    """
    from codesense.ql.term_resolution import TermResolver

    found: list[str] = []
    seen: set[str] = set()
    resolver = TermResolver(ctx)
    for raw in _WORD.findall(query):
        word = raw.casefold()
        if word in seen or len(word) < 2 or word in _STOPWORDS:
            continue
        # Preserve camel/underscore boundaries until the shared resolver has
        # attempted exact, affix and subtoken lookup. Folding here loses them.
        if resolver.symbol_ids(raw):
            seen.add(word)
            found.append(raw)
    return found


def _cohere(
    frag: Frag,
    ctx: EvalContext,
    seeds: int = 20,
    boost: float | None = None,
    *,
    progress: Progress | None = None,
) -> Frag:
    """Weight up candidates structurally near the strongest hits.

    Weighting, not filtering -- `reach` produces no scores, so replacing the
    fragment with its neighbourhood would throw away every lexical score. The
    increment is evidence rather than temporary ordering so the final rank,
    displayed score and explanation all observe the same boost.
    """
    return cohere(
        frag,
        ctx,
        seeds=seeds,
        boost=boost,
        _trace=lambda name, operator: _traced_operator(name, operator, progress),
    )


def _edge_estimate(ctx: EvalContext, sample: int = 300) -> int:
    """Roughly how many edges the graph holds.

    Sampled rather than counted: the number goes into a prompt to give the
    model a sense of scale, and walking the whole store for a figure used that
    way is not worth the wait.
    """
    total = ctx.symbols.count()
    if total <= 0:
        return 0
    checked = min(total, sample)
    seen = sum(ctx.edges.degree(i) for i in range(1, checked + 1))
    return int(seen * total / checked)
