"""Generating a query script directly.

Unlike the `codesense.ql.compile` route, the model writes the executable query
script directly instead of first producing a structured intermediate form.
The base prompt stays project-vocabulary-free. Ultra-codegen may additionally
provide structured understanding; both routes share generation and repair.

A script expresses things the intermediate form cannot: temporaries,
conditionals and arbitrary composition -- which is why chapter 06 chose
scripts over JSON plans in the first place.

Output must pass `codesense.ql.script`'s whitelist check before it runs.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence

from codesense.llm.config import INHERIT_THINKING, LlmConfig, validate_enable_thinking
from codesense.llm.languages import language_context
from codesense.llm.schema import QueryUnderstandingResult, RetrievalBrief
from codesense.llm.usage import UsageTracker, record_active_openai_usage
from codesense.ql.probe import ProbeReport

__all__ = ["OPERATOR_SPEC", "PROMPT", "ScriptGenerator"]

# A stable model-side pool, independent of the caller's final result limit.
CODEGEN_CANDIDATE_LIMIT = 20

_BASE_OPERATOR_SPEC = """\
Available operators. Every operator returns a Frag, a code subgraph with evidence.

- eval_unit(unit, ctx): lexical/annotation/modifier retrieval with scores.
- match(terms, ctx, *, name="", concept="", weight=0.5, kind=None, language=None,
  file=None): flat lexical retrieval; terms accepts strings, Term, sequences of
  strings/Terms/(text, weight) pairs, or a text-to-weight mapping. ctx may be omitted.
- only(frag, *, kind=None, file=None, language=None, where=None): attribute filter.
  file narrows existing candidates by exact path, glob (* or ?), directory prefix,
  or complete path segments/basename; it does not retrieve missing candidates.
  Use file only for explicitly requested paths, filenames or directories.
  Do not turn component or feature topics into file path filters.
  For multiple patterns use a sequence: file=("pkg/a/*", "pkg/b/*");
  glob supports * and ?; it does not support | to join patterns.
- top(frag, n, *, by=None): highest-scoring n; score_of(frag, id, by=None) reads a score.
- boost(base, signal, *, factor=0.5, label="", max_boost_ratio=1.0): bounded
  soft evidence for the same answer; preserves exactly the base nodes.
- cohere(frag, ctx, *, seeds=20, boost=0.20, edge=("calls", "contains"), hops=(1, 2)):
  reweight existing candidates near strong seeds before final top(); adds no nodes.
  An integer hops means exactly that many hops; boost=0 disables weighting.
- project(frag, ctx, *, edge, direction="forward", kind=None, include_self=False):
  evidence-preserving projection across exactly one edge. Important edges are
  references, imports, contains, calls, and in_file.
- reach(frag, ctx, *, edge, direction, hops): cheap reachable nodes, without paths.
- hop(src, dst, ctx, *, edge, direction, hops, avoid=None, min_confidence=0.0,
  max_paths=10000): matching paths; use only when the path itself is required.
- degree(frag, ctx, *, min_in=None, max_in=None, min_out=None, max_out=None,
  edge="calls"): graph-degree filter.
- intent(frag, criterion, ctx, *, threshold=0.5, max_items=60): expensive LLM
  judgement. It is real only when semantic judging is enabled for this search.

Frag supports |, &, -, len(), .nodes and .induced(ids). Build retrieval units with:
QueryUnit(name, concept="", satisfiers=(), combine="noisy_or");
Term(value, source="literal", weight=1.0, reason="") — no exact= parameter;
LexicalSatisfier(terms, weight=0.5, fields=None);
AnnotationSatisfier(units=(), names=(), weight=0.9);
ModifierSatisfier(modifiers=(), weight=0.6).
Known singleton/list inputs normalize to tuples. Operators may omit ctx;
explicit positional ctx and ctx=ctx remain valid.

Key semantics:
- eval_unit creates scored evidence. reach creates structural nodes, so never replace
  the scored candidate set with a reach result. project carries source evidence.
- Different concepts usually match different elements: retrieve them separately and
  connect them through graph edges instead of intersecting unrelated lexical hits.
- Use boost for auxiliary evidence about the same target. Use | when multiple
  independent targets must each be returned; boost cannot retrieve signal-only nodes.
- boost and cohere only reweight existing candidates in the input fragment;
  neither adds missing nodes. Retrieve missing candidates with additional match,
  project, or | union before weighting.
- kind="function" and kind="class" are exact; callable groups functions/methods/
  constructors, type groups all type declarations.
- `contains` edges point from a container to its direct member. Forward projection
  from a type finds its members; backward projection from a member finds its owning
  type. Never project backward over `contains` with `kind="method"`, because the
  backward result is a container.
- For a general type or owner use kind="type" or omit kind. Use kind="class"
  only when the query explicitly requires that exact declaration kind.
- For multi-concept exploration build a broad base with a weighted match mapping
  or | union of coequal core concepts before boost/cohere. Keep discriminative
  domain terms in the base, not just in auxiliary boost branches while generic
  work/index/parse terms carry the base.
- When stronger domain anchors exist, use generic action verbs (such as
  render/update/display/run) primarily as auxiliary scoring signals (for example,
  via boost over existing domain candidates) rather than expanding the base
  candidate set with an unanchored branch. Explicit code identifiers or the sole
  concept asked by the query are exempt from this restriction.
- An exact symbol can be a primary anchor; for callers, consumers or implementations,
  project to the requested result endpoint instead of stopping at the source symbol.
  Never intersect a non-empty fragment with an empty fragment. If a secondary
  branch is empty, or a strict intersection becomes empty, fall back to the primary
  anchor, preferably after structural narrowing.
- `direction="backward"` finds sources pointing at a matched target.
"""

_JAVA_OPERATOR_CONTEXT = """\

A source-level Java type may be a class, interface, record, enum, or annotation_type.
Use kind="type" for all of them. Files referencing PageRequest can be found by
matching PageRequest, projecting backward over references/imports, then forward
over in_file with kind="file".

Type and method hierarchy edges point from concrete to abstract: extends,
implements, and overrides. Use backward projection from an abstract type or
method to find implementations or overrides. These lightweight Java relations
may have confidence below 1.0.
"""

_EXAMPLE = """\

Example A: broad weighted retrieval before optional neighbourhood weighting:
base = match(
    {"cache": 1.0, "evict": 0.9, "watermark": 0.9, "buffer": 0.8, "write": 0.6},
    concept="buffer cache eviction and write handling",
)
aux = match(["flush", "watermark", "limit"], concept="eviction trigger")
weighted = boost(base, reach(aux, edge="calls", direction="any", hops=(1, 2)), label="trigger")
candidates = cohere(weighted)
answer = candidates

Example B: coequal components contribute candidates before weighting:
producer = match(["dispatch", "queue", "schedule"], concept="task dispatch")
consumer = match(["worker", "retry", "backoff"], concept="worker retry handling")
candidates = cohere(producer | consumer)
answer = candidates
"""

# Legacy empty-language prompts keep the complete Java reference.
OPERATOR_SPEC = _BASE_OPERATOR_SPEC + _JAVA_OPERATOR_CONTEXT + _EXAMPLE

PROMPT = """\
You are generating a query script for a code retrieval system.

Codebase: {project} ({symbols} symbols, {edges} edges)
Query: {query}
Semantic judging: {judging}

{spec}

Search strategy and constraints:

1. Split the query into concepts. Use exact identifiers and concise query-derived
   synonyms, weighting the most discriminative terms more strongly.
2. Prefer match for broad retrieval. Do not default to only(kind=...); filter a
   result kind only when explicitly requested. For variable/constant noise when
   answers may include functions and types, use
   only(candidates, kind=("callable", "type")), not callable alone.
   Use eval_unit for annotation/modifier signals and language filters when required.
3. Express stated relations with exact graph edges. Use project for one-hop result
   transformation, reach for neighbourhood signals, and hop only for required paths.
   Use boost for auxiliary evidence about the same target and cohere for local graph
   weighting. For coequal core concepts use a weighted match mapping or | union
   as the broad base before weighting; do not demote core domain terms to boost.
4. Preserve scored evidence and delay top() until cheap filtering/projection is done.
5. When judging is enabled and structural evidence still cannot decide correctness,
   call intent last with the full query-specific criterion and at most 60 candidates.
   When judging is disabled, do not call intent; return the best cheap result.

Output the script only, with no explanation. The script must:
- assign its result to a variable named `answer`
- Return the full scored candidate set directly with `answer = candidates`
  (do not add a final framework cap `top(candidates, N)`; reserve `top()` for
  explicit sub-queries, seed narrowing, or operator arguments).
- use `ctx` and the operators listed above directly (**write no imports**)
- use comments to say **why the steps are ordered this way**, not what the
  operators do

`for` / `while` / `if` / `def` are allowed, but loops must terminate (there is
a step limit). No imports, and nothing beyond the operators and Frag.
"""

REPAIR_PROMPT = """\
{original_prompt}

The previous script failed static validation or runtime execution (see Diagnostic).
Repair the reported error while preserving its retrieval intent. Output the complete
corrected script only, with no explanation.

Diagnostic: {diagnostic}
Previous script:
```python
{script}
```
"""

_FENCE = re.compile(r"```(?:python)?\s*(.*?)```", re.S)

_log = logging.getLogger(__name__)


def _generation_prompt(
    query: str,
    project: str,
    *,
    symbols: int,
    edges: int,
    judge_enabled: bool,
    understanding: QueryUnderstandingResult | None = None,
    languages: Sequence[str] = (),
    brief: RetrievalBrief | None = None,
    probe: ProbeReport | None = None,
    candidate_limit: int = CODEGEN_CANDIDATE_LIMIT,
) -> str:
    """Keep plain codegen unchanged; reuse the same context during repair.

    ``candidate_limit`` is kept only for source compatibility; V2 generation
    prompts never depend on downstream rerank pool budgets.
    """
    _ = candidate_limit
    languages = tuple(sorted({name.strip().lower() for name in languages if name.strip()}))
    prompt = PROMPT.format(
        project=project,
        query=query,
        spec=(
            OPERATOR_SPEC
            if not languages
            else _BASE_OPERATOR_SPEC
            + (_JAVA_OPERATOR_CONTEXT if "java" in languages else "")
            + _EXAMPLE
        ),
        symbols=f"{symbols:,}",
        edges=f"{edges:,}",
        judging="enabled" if judge_enabled else "disabled",
    )
    if brief is not None:
        prompt += (
            "\nRetrieval Brief (advisory; original query remains authoritative):\n"
            + json.dumps(brief.model_dump(mode="json"), ensure_ascii=False)
            + "\nGrounded synthesis principles:\n"
            "1. Probe eligible_df/status describe scored retrieval, not just raw index matches. "
            "Avoid miss terms, cautiously downweight generic terms, "
            "and consider unlisted_query_terms.\n"
            "2. Core is the returned subject: callers/consumers can be core. "
            "For explore/definition queries use one broad weighted match over core terms; "
            "use | for independent subjects that must each be returned. "
            "Use boost(base, ...) for background/disambiguation context or auxiliary signals "
            "(such as generic actions/states) describing the same returned subject—never place "
            "an independent returned subject solely inside a boost branch (boost adds no nodes). "
            "For callers/implementations, project from an anchor to the returned endpoint "
            "rather than demoting it to boost; retain the anchor itself (via include_self=True "
            "or callers | anchor) only when the query asks for the callee's own code as well.\n"
            "3. Graph entries are indexed relation evidence with direction and confidence; "
            "missing edges do not imply absence of a relationship. Keep reasonable lexical recall. "
            "Use project to add related low-overlap nodes, union with the base, "
            "then cohere(candidates) and assign `answer = candidates`.\n"
            "4. Compare your base to base_preview and make targeted improvements. Preview is "
            "evidence, not a predefined script variable; "
            "rebuild it with the documented operators.\n"
            "5. boost/cohere add no nodes. When targets is empty [], do not add "
            "only(..., kind='callable') (that drops classes/types) or turn component topics "
            "into file path filters. Assign `answer = candidates` without a final "
            "framework `top()`.\n"
        )
    elif understanding is not None:
        payload = json.dumps(understanding.model_dump(mode="json"), ensure_ascii=False)
        prompt += (
            "\nStructured query understanding (advisory):\n"
            "Use its terms, groups and relations as proposals, not mandatory intersections.\n"
            "Keep the original query authoritative; result kinds are enforced by the caller.\n"
            "For coequal core units without explicit relations, combine them with | before boost;\n"
            "do not demote core units to auxiliary signals.\n"
            f"```json\n{payload}\n```\n"
        )
    if probe is not None:
        prompt += "\nGrounded Probe:\n" + probe.render_for_prompt() + "\n"
    return prompt + language_context(languages, mode="codegen")


class ScriptGenerator:
    """Have the model write the query script itself."""

    def __init__(
        self,
        config: LlmConfig,
        session: object | None = None,
        *,
        usage_tracker: UsageTracker | None = None,
        enable_thinking: object = INHERIT_THINKING,
    ) -> None:
        self._enable_thinking = validate_enable_thinking(enable_thinking, allow_inherit=True)
        self._config = config
        self._session = session
        self._usage_tracker = usage_tracker

    def generate(
        self,
        query: str,
        project: str,
        vocabulary: Sequence[tuple[str, int]] = (),
        *,
        symbols: int,
        edges: int,
        judge_enabled: bool = False,
        understanding: QueryUnderstandingResult | None = None,
        languages: Sequence[str] = (),
        brief: RetrievalBrief | None = None,
        probe: ProbeReport | None = None,
        candidate_limit: int = CODEGEN_CANDIDATE_LIMIT,
    ) -> str | None:
        """Generate a script without embedding the project vocabulary.

        ``vocabulary`` remains accepted for source compatibility with callers
        from before codegen stopped sending it to the model.
        """
        prompt = _generation_prompt(
            query,
            project,
            symbols=symbols,
            edges=edges,
            judge_enabled=judge_enabled,
            understanding=understanding,
            languages=languages,
            brief=brief,
            probe=probe,
            candidate_limit=candidate_limit,
        )
        content = self._ask(prompt)
        return _script_from_content(content)

    def repair(
        self,
        query: str,
        project: str,
        script: str,
        diagnostic: str,
        *,
        symbols: int,
        edges: int,
        judge_enabled: bool = False,
        understanding: QueryUnderstandingResult | None = None,
        languages: Sequence[str] = (),
        brief: RetrievalBrief | None = None,
        probe: ProbeReport | None = None,
        candidate_limit: int = CODEGEN_CANDIDATE_LIMIT,
    ) -> str | None:
        """Repair static or bounded runtime failures using the original query context."""
        original_prompt = _generation_prompt(
            query,
            project,
            symbols=symbols,
            edges=edges,
            judge_enabled=judge_enabled,
            understanding=understanding,
            languages=languages,
            brief=brief,
            probe=probe,
            candidate_limit=candidate_limit,
        )
        content = self._ask(
            REPAIR_PROMPT.format(
                original_prompt=original_prompt,
                script=script,
                diagnostic=diagnostic,
            ),
            stage="codegen_repair",
        )
        return _script_from_content(content)

    def _ask(self, prompt: str, *, stage: str = "codegen") -> str | None:
        session = self._session
        if session is None:
            import requests

            session = requests.Session()
        attempted = recorded = False
        try:
            attempted = True
            response = session.post(  # type: ignore[attr-defined]
                f"{self._config.base_url.rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {self._config.api_key}"},
                json={
                    "model": self._config.model,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0,
                    **self._config.thinking_payload("codegen", self._enable_thinking),
                },
                timeout=self._config.timeout,
            )
            body = response.json()
            record_active_openai_usage(
                stage, body.get("usage"), model=self._config.model, tracker=self._usage_tracker
            )
            recorded = True
            response.raise_for_status()
            return str(body["choices"][0]["message"]["content"])
        except Exception as exc:  # noqa: BLE001 -- generation failures must degrade
            _log.warning("code generation request failed (%s)", type(exc).__name__)
            return None
        finally:
            if attempted and not recorded:
                record_active_openai_usage(
                    stage, None, model=self._config.model, tracker=self._usage_tracker
                )


def _script_from_content(content: str | None) -> str | None:
    """Strip an optional code fence from either generation response."""
    if content is None:
        return None
    fenced = _FENCE.search(content)
    return (fenced.group(1) if fenced else content).strip()
