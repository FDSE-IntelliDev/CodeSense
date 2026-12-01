"""Small JSON-serializable objects shared by trace adapters and query mining."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "CodeLocation",
    "PreparedQuery",
    "SearchTaskSegment",
    "ToolCall",
    "TraceCase",
    "TraceEvent",
    "UsageEvidence",
]


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str | None
    name: str
    arguments: str | None

    def to_dict(self) -> dict[str, object]:
        return {"id": self.id, "name": self.name, "arguments": self.arguments}


@dataclass(frozen=True, slots=True)
class TraceEvent:
    index: int
    role: str
    text: str
    tool_name: str | None = None
    tool_input: str | None = None
    tool_output: str | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "index": self.index,
            "role": self.role,
            "text": self.text,
            "tool_name": self.tool_name,
            "tool_input": self.tool_input,
            "tool_output": self.tool_output,
            "tool_calls": [call.to_dict() for call in self.tool_calls],
            "tool_call_id": self.tool_call_id,
        }


@dataclass(frozen=True, slots=True)
class TraceCase:
    repo: str
    language: str
    instance_id: str
    trajectory_id: str
    issue_statement: str
    base_commit: str | None
    events: tuple[TraceEvent, ...]
    raw: Mapping[str, object]
    answer: tuple[CodeLocation, ...] = ()
    gold_error: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "repo": self.repo,
            "language": self.language,
            "instance_id": self.instance_id,
            "trajectory_id": self.trajectory_id,
            "issue_statement": self.issue_statement,
            "base_commit": self.base_commit,
            "events": [event.to_dict() for event in self.events],
            "raw": dict(self.raw),
            "answer": [location.to_dict() for location in self.answer],
            "gold_error": self.gold_error,
        }


@dataclass(frozen=True, slots=True)
class CodeLocation:
    file: str
    functions: tuple[str, ...]
    classes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {"file": self.file, "functions": list(self.functions), "classes": list(self.classes)}


@dataclass(frozen=True, slots=True)
class UsageEvidence:
    file: str
    functions: tuple[str, ...]
    event_index: int
    kind: str
    classes: tuple[str, ...] = ()
    search_event_id: int | None = None
    search_call_id: str | None = None
    search_result_event_ids: tuple[int, ...] = ()
    usage_call_id: str | None = None
    usage_call_index: int | None = None
    usage_result_event_ids: tuple[int, ...] = ()

    def to_dict(self) -> dict[str, object]:
        result: dict[str, object] = {
            "file": self.file,
            "functions": list(self.functions),
            "classes": list(self.classes),
            "event_index": self.event_index,
            "kind": self.kind,
        }
        if self.search_event_id is not None:
            result.update(
                search_event_id=self.search_event_id,
                search_call_id=self.search_call_id,
                search_result_event_ids=list(self.search_result_event_ids),
                usage_call_id=self.usage_call_id,
                usage_call_index=self.usage_call_index,
                usage_result_event_ids=list(self.usage_result_event_ids),
            )
        return result


@dataclass(frozen=True, slots=True)
class SearchTaskSegment:
    """Original trace events selected for one independent search task."""

    event_ids: tuple[int, ...]
    summary: str
    first_search_event_index: int | None = None


@dataclass(frozen=True, slots=True)
class PreparedQuery:
    query_id: str
    repo: str
    instance_id: str
    trajectory_id: str
    issue_statement: str
    query: str
    answer: tuple[CodeLocation, ...]
    #: Repository revision the gold was mined against. Carried through so the
    #: evaluator can check out the exact version instead of the latest HEAD.
    base_commit: str | None = None
    trace_answer: tuple[CodeLocation, ...] = ()
    candidate_answers: tuple[CodeLocation, ...] = ()
    usage_evidence: tuple[UsageEvidence, ...] = ()
    anchor_terms: tuple[str, ...] = ()
    semantic_constraints: tuple[str, ...] = ()
    source_event_indices: tuple[int, ...] = ()
    result_event_indices: tuple[int, ...] = ()
    strategy: str = ""
    source_events: tuple[TraceEvent, ...] = ()
    provenance: Mapping[str, object] = field(default_factory=dict)
    segment_event_indices: tuple[int, ...] = ()
    segment_summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "repo": self.repo,
            "instance_id": self.instance_id,
            "trajectory_id": self.trajectory_id,
            "issue_statement": self.issue_statement,
            "query": self.query,
            "base_commit": self.base_commit,
            "answer": [location.to_dict() for location in self.answer],
            "trace_answer": [location.to_dict() for location in self.trace_answer],
            "candidate_answers": [location.to_dict() for location in self.candidate_answers],
            "usage_evidence": [item.to_dict() for item in self.usage_evidence],
            "anchor_terms": list(self.anchor_terms),
            "semantic_constraints": list(self.semantic_constraints),
            "source_event_indices": list(self.source_event_indices),
            "result_event_indices": list(self.result_event_indices),
            "strategy": self.strategy,
            "source_events": [event.to_dict() for event in self.source_events],
            "provenance": dict(self.provenance),
            "segment_event_indices": list(self.segment_event_indices),
            "segment_summary": self.segment_summary,
        }
