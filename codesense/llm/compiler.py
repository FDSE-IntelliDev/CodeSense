"""Natural language to related terms plus a judging criterion.

**The division of labour**: the model does NLP, statistics does optimisation.

The model **proposes**, statistics **validates**, statistics
**parameterises** -- three stages, not a choice between two.

Here the model does what it is good at: read the query, pick relevant terms,
group them by meaning, say whether the query means "A-related code calls
B-related code", and write one falsifiable sentence of intent. All of that is
reading comprehension.

But its proposals **do not take effect directly**: groups must pass a
cohesion check (do the terms in a group really land on the same symbols?),
relations must pass an edge-density check (does the relation hold in this
codebase?), and kind preferences and execution order are never asked of it at
all -- those are statistical questions
(`codesense.ql.compile.validate` / `build` / `planner`).

Both extremes were tried and neither works: let the model decide everything
and R@100 is 21%; keep it away from structure entirely and it is 47% but the
graph goes unused. **Proposing is a semantic problem, validating is a
statistical one.**

This lives in `codesense.llm` rather than `codesense.ql` because the QL layer
is contractually standard-library only.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from pydantic import ValidationError

from codesense.llm.config import INHERIT_THINKING, LlmConfig, validate_enable_thinking
from codesense.llm.languages import language_context
from codesense.llm.schema import QueryUnderstandingResult, query_understanding_response_format
from codesense.llm.usage import UsageTracker, record_active_openai_usage

__all__ = ["PROMPT", "REPAIR_PROMPT", "QueryUnderstanding"]

_log = logging.getLogger(__name__)

PROMPT = """\
Interpret this query for a code retrieval system.
Return exactly one JSON object matching the supplied response schema.

Codebase: {project}
Query: {query}

Representative terms repeatedly used in this project. The number after each
term is how many code elements contain it. Prefer project terminology when
useful, but you may emit terms outside this sample; later grounding maps
semantic terms to project spellings:
{vocab}

Requirements:
- Divide the query into named semantic units. Keep one unit when the query is
  about one thing; split only when it genuinely names distinct concepts.
- Each unit must include the query phrases it represents and useful semantic
  terms. Mark a term literal when the query says it directly, synonym when it
  is interchangeable, and derived when it is project- or code-related but not
  interchangeable. Give every term a relevance weight and concise reason.
- Avoid generic terms such as get, set, and value.
- Use relations only when the query explicitly means calls, contains,
  references, imports, in_file, extends, implements, or overrides. Hierarchy
  edges point from the concrete declaration to its abstract declaration. Both
  endpoints normally name units. When
  the requested answer is the unknown side of a relation, use exactly one
  result endpoint to state whether the returned objects are the source or the
  target of that relation.
- Targets are hard result kinds. Supported meanings are file, type, class,
  interface, enum, record, function, method, constructor, field, variable, and
  annotation. Use an empty target list when the query does not request a kind.
  Set targets only when explicitly requested as the returned object type.
  For logic or flow queries, use [] unless a result kind is explicit. A class
  mentioned as a search anchor is not automatically a class result target.
  Do not infer function/method targets merely because a behavior seems implemented
  by functions or methods; configurations, state and formats may involve types too.
  Only request file targets when the query asks for files themselves (find/list
  files satisfying conditions). For definition locations, module ownership or
  cross-component consumers, keep targets [] unless a returned object kind is
  explicitly required. Decide from the requested object, not How/Where prefixes.
- Annotations may name framework annotations absent from the vocabulary.
- The criterion must be specific and falsifiable for optional result judging.
"""

REPAIR_PROMPT = """\
{original_prompt}
The previous structured query failed schema validation.

Diagnostic:
{diagnostic}

Previous response:
{previous_response}

Return a complete corrected JSON object matching the original schema.
"""


class QueryUnderstanding:
    """Interpret the query. Structure and optimisation belong to
    `codesense.ql.compile`."""

    def __init__(
        self,
        config: LlmConfig,
        session: object | None = None,
        *,
        max_repairs: int = 1,
        usage_tracker: UsageTracker | None = None,
        enable_thinking: object = INHERIT_THINKING,
    ) -> None:
        if max_repairs < 0:
            raise ValueError("max_repairs must be non-negative")
        self._enable_thinking = validate_enable_thinking(enable_thinking, allow_inherit=True)
        self._config = config
        self._session = session
        self._max_repairs = max_repairs
        self._usage_tracker = usage_tracker

    def understand(
        self,
        query: str,
        project: str,
        vocabulary: Sequence[tuple[str, int]],
        *,
        languages: Sequence[str] = (),
    ) -> QueryUnderstandingResult | None:
        """Interpret: pick terms, score them, group by meaning, state
        relations, write a criterion.

        **These are all proposals** -- groups and relations take effect only
        after passing `codesense.ql.compile.validate`'s statistical checks.

        Returns None on failure; the caller decides whether to degrade or
        give up.
        """
        original_prompt = PROMPT.format(
            project=project,
            query=query,
            vocab=_format_vocabulary(vocabulary),
        ) + language_context(languages, mode="understanding")
        prompt = original_prompt
        for attempt in range(self._max_repairs + 1):
            message = self._ask(
                prompt, stage="understanding_repair" if attempt else "understanding"
            )
            if message is None:
                return None
            if message.get("refusal"):
                _log.warning("query understanding was refused")
                return None
            content = message.get("content")
            if not isinstance(content, str) or not content:
                _log.warning("query understanding response has no content")
                return None
            try:
                return QueryUnderstandingResult.model_validate_json(content)
            except ValidationError as exc:
                details = _validation_details(exc)
                _log.warning("query understanding schema validation failed: %s", details)
                if attempt >= self._max_repairs:
                    return None
                # A repair sees the same schema-bearing prompt as the first call,
                # plus the exact rejected output and validator diagnostic.
                prompt = REPAIR_PROMPT.format(
                    original_prompt=original_prompt,
                    diagnostic=details,
                    previous_response=content,
                )
        return None

    def _ask(self, prompt: str, *, stage: str = "understanding") -> dict[str, object] | None:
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
                    **self._config.thinking_payload("compiler", self._enable_thinking),
                    "response_format": query_understanding_response_format(),
                },
                timeout=self._config.timeout,
            )
            body = response.json()
            record_active_openai_usage(
                stage, body.get("usage"), model=self._config.model, tracker=self._usage_tracker
            )
            recorded = True
            response.raise_for_status()
            message = body["choices"][0]["message"]
            if not isinstance(message, dict):
                raise TypeError("response message is not an object")
            return message
        except Exception as exc:  # noqa: BLE001 -- compilation must degrade, not kill the query
            _log.warning("compilation request failed (%s)", type(exc).__name__)
            return None
        finally:
            if attempted and not recorded:
                record_active_openai_usage(
                    stage, None, model=self._config.model, tracker=self._usage_tracker
                )


def _format_vocabulary(vocabulary: Sequence[tuple[str, int]]) -> str:
    """Render bounded project context while tolerating old in-process callers."""
    rendered: list[str] = []
    for item in vocabulary:
        if isinstance(item, str):
            rendered.append(item)
        else:
            term, document_frequency = item
            rendered.append(f"{term}:{document_frequency}")
    return ", ".join(rendered)


def _validation_details(exc: ValidationError) -> str:
    """Compact Pydantic errors for a repair prompt and operator logs."""
    return "; ".join(
        f"{'.'.join(map(str, error['loc'])) or '<root>'}: {error['msg']}"
        for error in exc.errors(include_url=False, include_input=False)
    )
