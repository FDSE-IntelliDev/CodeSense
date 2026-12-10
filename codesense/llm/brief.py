"""A compact semantic brief for script synthesis, independent of planning."""

from __future__ import annotations

import logging
from collections.abc import Sequence

from pydantic import ValidationError

from codesense.llm.compiler import REPAIR_PROMPT, _format_vocabulary, _validation_details
from codesense.llm.config import INHERIT_THINKING, LlmConfig, validate_enable_thinking
from codesense.llm.languages import language_context
from codesense.llm.schema import RetrievalBrief, retrieval_brief_response_format
from codesense.llm.usage import UsageTracker, record_active_openai_usage

_log = logging.getLogger(__name__)

PROMPT = """Extract a Retrieval Brief for code search.
Return exactly one JSON object matching the supplied response schema.
Fields: intent_kind, concepts (each with name, concept, role=core|context,
terms=[{value, source, weight}]), relations (source, target, edges),
targets (list of hard result kinds), criterion.

Concept and term rules:
- Each concept's name must be a short unique snake_case key (e.g. worksheet_interface,
  file_reading), while concept holds the prose description.
- Core means a code subject or responsibility the requested results must cover; multiple concepts
  may be core. At least one concept must be core.
- Do not demote an explicitly requested subject to context merely because it is secondary in the
  workflow.
- Context means background, disambiguation, or a relation anchor. A mentioned dependency or
  relation anchor is not automatically core; make it core only when its own code is also part of
  the requested answer.
- By default, for find_callers_or_consumers, callers/consumers are core and the called entity is
  an anchor (unless the query also asks for the callee's own code).
- By default, for find_implementations, implementations are core; the interface is an anchor.
- Use atomic terms or valid code identifiers. Preserve CamelCase/snake_case, whole domain words
  (do not split intact words like subfield into generic fragments like sub/field), and distinctive
  query words.
- Do not emit natural-language phrases with spaces/hyphens or invented truncated stems.
- Terms may be literal, synonym or derived associations; project vocabulary is a sample, not a
  whitelist.

Relation rules:
- Only state relations explicitly requested: contains is container -> member; calls is caller ->
  callee; references/imports point from user/importer to referenced/imported entity;
  extends/implements/overrides point from concrete/subtype/overrider to abstract/base/overridden
  entity.
- Use result endpoints (kind="result", unit=null) for returned objects. When kind="unit", unit
  MUST copy one of your declared concepts[].name keys verbatim (exact match; never invent a new
  name, code symbol, or prose description).
- Example: {"source": {"kind": "result", "unit": null}, "target": {"kind": "unit", "unit":
  "worksheet_interface"}, "edges": ["implements"]}. Leave relations as [] unless the query
  explicitly states a structural dependency.

Target rules (hard result kinds):
- Supported values: file, type, class, interface, enum, record, function, method, constructor,
  field, variable, annotation.
- Use an empty list [] for targets whenever the query does not explicitly request a specific
  returned object kind.
- Decide from the explicitly requested returned object, not from How/Where prefixes alone (a query
  starting with How/Where may still explicitly ask for files or classes, while a logic or flow
  query without an explicit output kind must use []).
- Do not infer function/method targets merely because a behavior is described; configurations,
  state and formats often involve types/classes too. A class mentioned as a search anchor is not
  automatically a class result target.
- Only request file targets when the query asks for files themselves (find/list files satisfying
  conditions). Retain the original query as authoritative."""


class RetrievalBriefExtractor:
    """Generate and, if necessary, repair one typed semantic brief."""

    def __init__(
        self,
        config: LlmConfig,
        session: object | None = None,
        *,
        max_repairs: int = 1,
        usage_tracker: UsageTracker | None = None,
        enable_thinking: object = INHERIT_THINKING,
    ):
        if isinstance(max_repairs, bool) or not isinstance(max_repairs, int) or max_repairs < 0:
            raise ValueError("max_repairs must be a non-negative integer")
        self._enable_thinking = validate_enable_thinking(enable_thinking, allow_inherit=True)
        self._config, self._session, self._max_repairs = config, session, max_repairs
        self._usage_tracker = usage_tracker
        self.last_attempts: int = 0
        self.last_error: str | None = None
        self.last_repair_diagnostics: list[str] = []

    def extract(
        self,
        query: str,
        project: str,
        vocabulary: Sequence[tuple[str, int]],
        *,
        languages: Sequence[str] = (),
    ) -> RetrievalBrief | None:
        """Keep the original prompt and exact diagnostic in bounded schema repairs."""
        self.last_attempts = 0
        self.last_error = None
        self.last_repair_diagnostics = []
        original = (
            PROMPT
            + f"\nProject: {project}\nQuery: {query}\nVocabulary:\n"
            + _format_vocabulary(vocabulary)
            + language_context(languages, mode="understanding")
        )
        prompt = original
        for attempt in range(self._max_repairs + 1):
            self.last_attempts = attempt + 1
            message = self._ask(prompt, stage="brief_repair" if attempt else "brief")
            if not message:
                return None
            if message.get("refusal"):
                self.last_error = f"provider refused retrieval brief: {message.get('refusal')}"
                return None
            content = message.get("content")
            if not isinstance(content, str) or not content:
                self.last_error = "retrieval brief response had no text content"
                return None
            try:
                brief = RetrievalBrief.model_validate_json(content)
                self.last_error = None
                return brief
            except ValidationError as exc:
                diagnostic = _validation_details(exc)
                self.last_repair_diagnostics.append(diagnostic)
                self.last_error = f"schema validation failed: {diagnostic}"
                _log.warning("retrieval brief schema validation failed: %s", diagnostic)
                if attempt >= self._max_repairs:
                    return None
                prompt = REPAIR_PROMPT.format(
                    original_prompt=original, diagnostic=diagnostic, previous_response=content
                )
        return None

    def _ask(self, prompt: str, *, stage: str = "brief") -> dict[str, object] | None:
        """Provider failures are optional-stage failures, never search failures."""
        attempted = recorded = False
        try:
            session = self._session
            if session is None:
                import requests

                session = requests.Session()
            attempted = True
            response = session.post(  # type: ignore[attr-defined]
                f"{self._config.base_url.rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {self._config.api_key}"},
                json={
                    "model": self._config.model,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0,
                    **self._config.thinking_payload("brief", self._enable_thinking),
                    "response_format": retrieval_brief_response_format(),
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
                self.last_error = "provider response message was not an object"
                return None
            return message
        except Exception as exc:  # noqa: BLE001 -- callers retain ordinary codegen fallback
            self.last_error = f"{type(exc).__name__}: retrieval brief request failed"
            _log.warning("retrieval brief request failed (%s)", type(exc).__name__)
            return None
        finally:
            if attempted and not recorded:
                record_active_openai_usage(
                    stage, None, model=self._config.model, tracker=self._usage_tracker
                )
