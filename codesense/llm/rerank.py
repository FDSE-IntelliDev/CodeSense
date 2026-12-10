"""Optional single-call listwise LLM snippet reranker (Stage 2B).

Reads compact candidate code snippets (signature + docstring + first lines of
the body) and re-ranks or denoises the pre-screened candidate pool. Always
records provider token usage under stage ``"rerank"`` and degrades cleanly to
the static ranking on any transport, schema, or empty-selection failure.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass

from codesense.llm.config import INHERIT_THINKING, LlmConfig, validate_enable_thinking
from codesense.llm.usage import UsageTracker, record_active_openai_usage

__all__ = [
    "RerankCandidate",
    "RerankOutcome",
    "RerankSelection",
    "SnippetReranker",
    "rerank_response_format",
]

_log = logging.getLogger(__name__)
_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)
_RELEVANCE_RANK = {"high": 0, "medium": 1, "low": 2}

PROMPT = """\
You are reranking code retrieval candidates for a developer's query.

Query: {query}
Maximum results to keep: {limit}

Evaluate each candidate from its code snippet, file path, and structural
evidence—not just superficial name overlap.

Use tiered retention (rank first, prune conservatively):
- "high": Core handlers, entry points, primary implementations, and owning
  classes/types that directly answer the query. Place these first.
- "medium": Directly cooperating callers, callees, state/config helpers, or
  secondary files involved in the same workflow. Keep these after "high".
- "low": Indirectly related supporting definitions or cross-file counterparts
  that may still matter for understanding or modifying the feature. Keep these
  at the tail (up to {limit}) rather than dropping them aggressively.
- Drop a candidate ONLY when its code snippet clearly shows it is unrelated
  false-positive noise (for example, accidental keyword overlap in an unrelated
  subsystem).
- Snippets are bounded excerpts (and may be truncated, missing, or only show a
  declaration/signature). Do NOT drop a candidate merely because the relevant
  logic is not visible in the excerpt; when uncertain, keep it as "low" at the
  tail instead of deleting it.
- For multi-file tasks, try to keep at least one representative symbol from
  each relevant file instead of collapsing everything into a single file.
- Only select candidate IDs present in the list below; never invent IDs or
  duplicate them.

Candidates:
{candidates}

Return a JSON object matching the schema:
{{"selected": [{{"id": <int>, "relevance": "high"|"medium"|"low", "reason": "<brief reason>"}}]}}
"""


@dataclass(frozen=True, slots=True)
class RerankCandidate:
    """One pre-screened candidate presented to the listwise reranker."""

    candidate_id: int
    symbol_id: int
    static_rank: int
    kind: str
    name: str
    file: str
    line: int
    end_line: int
    source: str
    evidence: str
    snippet: str


@dataclass(frozen=True, slots=True)
class RerankSelection:
    """One validated selection returned by the model."""

    symbol_id: int
    relevance: str
    reason: str


@dataclass(frozen=True, slots=True)
class RerankOutcome:
    """Validated selections plus status/error metadata for audit persistence."""

    selections: tuple[RerankSelection, ...]
    status: str
    error: str | None = None


def rerank_response_format() -> dict[str, object]:
    """OpenAI-compatible strict JSON Schema for listwise candidate reranking."""
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "codesense_snippet_rerank",
            "strict": True,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["selected"],
                "properties": {
                    "selected": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["id", "relevance", "reason"],
                            "properties": {
                                "id": {"type": "integer"},
                                "relevance": {
                                    "type": "string",
                                    "enum": ["high", "medium", "low"],
                                },
                                "reason": {"type": "string"},
                            },
                        },
                    }
                },
            },
        },
    }


class SnippetReranker:
    """Single-call OpenAI-compatible listwise snippet reranker."""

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

    def rerank(
        self,
        query: str,
        candidates: Sequence[RerankCandidate],
        *,
        limit: int,
    ) -> RerankOutcome:
        """Return ordered selections, or ``status='fallback'`` on any failure."""
        if not candidates or limit <= 0:
            return RerankOutcome(selections=(), status="skipped")
        rendered = _render_candidates(candidates)
        prompt = PROMPT.format(query=query, limit=limit, candidates=rendered)
        content = self._ask(prompt)
        if content is None:
            return RerankOutcome(selections=(), status="fallback", error="rerank request failed")
        id_to_symbol = {item.candidate_id: item.symbol_id for item in candidates}
        parsed = _parse_selections(content, id_to_symbol, limit=limit)
        if not parsed:
            return RerankOutcome(
                selections=(),
                status="fallback",
                error="rerank output contained no valid candidate IDs",
            )
        return RerankOutcome(selections=tuple(parsed), status="completed")

    def _ask(self, prompt: str) -> str | None:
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
                    **self._config.thinking_payload("rerank", self._enable_thinking),
                    "response_format": rerank_response_format(),
                },
                timeout=self._config.timeout,
            )
            body = response.json()
            record_active_openai_usage(
                "rerank", body.get("usage"), model=self._config.model, tracker=self._usage_tracker
            )
            recorded = True
            response.raise_for_status()
            content = body["choices"][0]["message"]["content"]
            return str(content) if content is not None else None
        except Exception as exc:  # noqa: BLE001 -- rerank must degrade cleanly to static rank
            _log.warning("snippet rerank request failed (%s)", type(exc).__name__)
            return None
        finally:
            if attempted and not recorded:
                record_active_openai_usage(
                    "rerank", None, model=self._config.model, tracker=self._usage_tracker
                )


def _render_candidates(candidates: Sequence[RerankCandidate]) -> str:
    blocks: list[str] = []
    for item in candidates:
        header = (
            f"[id={item.candidate_id} | static_rank=#{item.static_rank} | {item.kind} {item.name} "
            f"| {item.file}:{item.line} | source={item.source}"
            + (f" | {item.evidence}" if item.evidence else "")
            + "]"
        )
        blocks.append(f"{header}\n{item.snippet}" if item.snippet else header)
    return "\n\n".join(blocks)


def _parse_selections(
    content: str,
    id_to_symbol: dict[int, int],
    *,
    limit: int,
) -> list[RerankSelection]:
    match = _FENCE.search(content)
    text = match.group(1) if match else content
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return []
    try:
        payload = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return []
    rows = payload.get("selected") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return []
    seen_symbols: set[int] = set()
    selections: list[RerankSelection] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_id = row.get("id")
        if isinstance(raw_id, bool) or not isinstance(raw_id, int):
            continue
        symbol_id = id_to_symbol.get(raw_id)
        if symbol_id is None or symbol_id in seen_symbols:
            continue
        seen_symbols.add(symbol_id)
        relevance = str(row.get("relevance") or "medium").lower()
        if relevance not in {"high", "medium", "low"}:
            relevance = "medium"
        reason = str(row.get("reason") or "").strip()[:240]
        selections.append(RerankSelection(symbol_id=symbol_id, relevance=relevance, reason=reason))
    # A high-relevance item may appear after limit in the model response.
    # Stable sorting preserves its within-tier order without losing it early.
    selections.sort(key=lambda item: _RELEVANCE_RANK[item.relevance])
    return selections[:limit]
