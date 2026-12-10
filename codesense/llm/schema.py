"""Strict semantic query IR exchanged with an LLM provider."""

from __future__ import annotations

import re
from enum import Enum
from functools import cache

from pydantic import BaseModel, ConfigDict, Field, model_validator

__all__ = [
    "BriefConcept",
    "BriefTerm",
    "ConceptRole",
    "IntentKind",
    "RetrievalBrief",
    "retrieval_brief_response_format",
    "EndpointKind",
    "QueryRelation",
    "QueryUnderstandingResult",
    "RelationEndpoint",
    "RelationKind",
    "SemanticTerm",
    "SemanticUnit",
    "TargetKind",
    "TermSource",
    "query_understanding_response_format",
]


class _StrictModel(BaseModel):
    """Reject provider fields the query compiler does not understand."""

    model_config = ConfigDict(extra="forbid")


class TermSource(str, Enum):
    LITERAL = "literal"
    SYNONYM = "synonym"
    DERIVED = "derived"


class TargetKind(str, Enum):
    FILE = "file"
    TYPE = "type"
    CLASS = "class"
    INTERFACE = "interface"
    ENUM = "enum"
    RECORD = "record"
    FUNCTION = "function"
    METHOD = "method"
    CONSTRUCTOR = "constructor"
    FIELD = "field"
    VARIABLE = "variable"
    ANNOTATION = "annotation"


class RelationKind(str, Enum):
    CALLS = "calls"
    CONTAINS = "contains"
    REFERENCES = "references"
    IMPORTS = "imports"
    IN_FILE = "in_file"
    EXTENDS = "extends"
    IMPLEMENTS = "implements"
    OVERRIDES = "overrides"


class EndpointKind(str, Enum):
    UNIT = "unit"
    RESULT = "result"


class SemanticTerm(_StrictModel):
    value: str = Field(min_length=1)
    source: TermSource
    weight: float = Field(ge=0.0, le=1.0)
    related_query_terms: list[str]
    reason: str


class SemanticUnit(_StrictModel):
    name: str = Field(min_length=1)
    concept: str = Field(min_length=1)
    query_terms: list[str]
    terms: list[SemanticTerm] = Field(min_length=1)


class RelationEndpoint(_StrictModel):
    kind: EndpointKind
    unit: str | None

    @model_validator(mode="after")
    def validate_role(self) -> RelationEndpoint:
        """A unit name belongs only to a concrete unit endpoint."""
        if self.kind is EndpointKind.RESULT and self.unit is not None:
            raise ValueError("result endpoint unit must be null")
        if self.kind is EndpointKind.UNIT and not self.unit:
            raise ValueError("unit endpoint must name a unit")
        return self


class QueryRelation(_StrictModel):
    source: RelationEndpoint
    target: RelationEndpoint
    edges: list[RelationKind] = Field(min_length=1)


class IntentKind(str, Enum):
    EXPLORE = "explore"
    LOCATE_DEFINITION = "locate_definition"
    TRACE_FLOW = "trace_flow"
    FIND_CALLERS_OR_CONSUMERS = "find_callers_or_consumers"
    FIND_IMPLEMENTATIONS = "find_implementations"


class ConceptRole(str, Enum):
    CORE = "core"
    CONTEXT = "context"


class BriefTerm(_StrictModel):
    value: str = Field(min_length=1)
    source: TermSource
    weight: float = Field(ge=0.0, le=1.0)


class BriefConcept(_StrictModel):
    name: str = Field(min_length=1)
    concept: str = Field(min_length=1)
    role: ConceptRole
    terms: list[BriefTerm] = Field(min_length=1)


class RetrievalBrief(_StrictModel):
    """Advisory retrieval subjects and anchors, independent of planner IR."""

    intent_kind: IntentKind
    concepts: list[BriefConcept] = Field(min_length=1)
    relations: list[QueryRelation]
    targets: list[TargetKind]
    criterion: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_contract(self) -> RetrievalBrief:
        """Normalize harmless term forms; reject ambiguous semantic contracts."""
        names = [c.name for c in self.concepts]
        if len(set(names)) != len(names):
            raise ValueError("concept names must be unique")
        if not any(c.role is ConceptRole.CORE for c in self.concepts):
            raise ValueError("at least one core concept is required")
        self.relations = _validate_relation_contract(self.relations, names)
        priority = {TermSource.LITERAL: 0, TermSource.SYNONYM: 1, TermSource.DERIVED: 2}
        concepts = []
        for concept in self.concepts:
            selected: dict[str, BriefTerm] = {}
            for term in concept.terms:
                values = (
                    [term.value]
                    if term.value.isidentifier() or not re.search(r"[\s-]", term.value)
                    else [v for v in re.split(r"[\s-]+", term.value) if len(v) >= 2]
                )
                for value in values:
                    key = value.casefold()
                    candidate = term.model_copy(update={"value": value})
                    previous = selected.get(key)
                    if previous is None or (-candidate.weight, priority[candidate.source]) < (
                        -previous.weight,
                        priority[previous.source],
                    ):
                        selected[key] = candidate
            if not selected:
                raise ValueError(f"concept {concept.name!r} has no usable atomic terms")
            concepts.append(concept.model_copy(update={"terms": list(selected.values())}))
        self.concepts = concepts
        self.targets = list(dict.fromkeys(self.targets))
        return self


def _canonical_concept_key(name: str) -> str:
    """Fold case and separator style (spaces/hyphens/underscores) for harmless lookup."""
    return re.sub(r"[\s_-]+", "", name).casefold()


def _validate_relation_contract(
    relations: list[QueryRelation], known: list[str]
) -> list[QueryRelation]:
    """Validate and canonically align relation endpoints against declared concepts.

    Unlike `QueryUnderstandingResult` (which feeds the single-result-relation
    `planned` compiler), an advisory `RetrievalBrief` may state multiple
    result-bound relations for composite queries (e.g., implementations of an
    interface that are instantiated during another stage). Harmless style or
    casing mismatches (e.g. ``worksheet_interface`` vs ``Worksheet interface``)
    are aligned to the exact declared ``concepts[].name`` when unambiguous.
    """
    exact = set(known)
    folded: dict[str, list[str]] = {}
    for name in known:
        key = _canonical_concept_key(name)
        if key:
            folded.setdefault(key, []).append(name)

    def _resolve(endpoint: RelationEndpoint) -> RelationEndpoint:
        if endpoint.kind is not EndpointKind.UNIT:
            return endpoint
        unit = endpoint.unit or ""
        if unit in exact:
            return endpoint
        matches = folded.get(_canonical_concept_key(unit), ())
        if len(matches) == 1:
            return endpoint.model_copy(update={"unit": matches[0]})
        raise ValueError(
            f"unit endpoint {unit!r} must name an existing concept (known: {', '.join(known)})"
        )

    normalized: list[QueryRelation] = []
    for relation in relations:
        source = _resolve(relation.source)
        target = _resolve(relation.target)
        if source.kind is EndpointKind.RESULT and target.kind is EndpointKind.RESULT:
            raise ValueError("a relation cannot have two result endpoints")
        if (
            source.kind is EndpointKind.UNIT
            and target.kind is EndpointKind.UNIT
            and source.unit == target.unit
        ):
            raise ValueError("a relation cannot connect a unit to itself")
        if source is relation.source and target is relation.target:
            normalized.append(relation)
        else:
            normalized.append(relation.model_copy(update={"source": source, "target": target}))
    return normalized


@cache
def retrieval_brief_response_format() -> dict[str, object]:
    """Strict provider format for the independent ultra-codegen first stage."""
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "retrieval_brief",
            "strict": True,
            "schema": RetrievalBrief.model_json_schema(),
        },
    }


class QueryUnderstandingResult(_StrictModel):
    units: list[SemanticUnit] = Field(min_length=1)
    relations: list[QueryRelation]
    targets: list[TargetKind]
    annotations: list[str]
    criterion: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_contract(self) -> QueryUnderstandingResult:
        """Validate references and normalize harmless provider duplicates."""
        unit_names = [unit.name for unit in self.units]
        if len(unit_names) != len(set(unit_names)):
            raise ValueError("unit names must be unique")
        known_units = set(unit_names)

        result_relations = 0
        for relation in self.relations:
            source, target = relation.source, relation.target
            for endpoint in (source, target):
                if endpoint.kind is EndpointKind.UNIT and endpoint.unit not in known_units:
                    raise ValueError("unit endpoint must name an existing unit")
            if source.kind is EndpointKind.RESULT or target.kind is EndpointKind.RESULT:
                result_relations += 1
            if source.kind is EndpointKind.RESULT and target.kind is EndpointKind.RESULT:
                raise ValueError("a relation cannot have two result endpoints")
            if (
                source.kind is EndpointKind.UNIT
                and target.kind is EndpointKind.UNIT
                and source.unit == target.unit
            ):
                raise ValueError("a relation cannot connect a unit to itself")
        if result_relations > 1:
            raise ValueError("at most one result-bound relation is supported")

        seen_terms: set[str] = set()
        normalized_units: list[SemanticUnit] = []
        for unit in self.units:
            unique_terms: list[SemanticTerm] = []
            for term in unit.terms:
                key = term.value.casefold()
                if key in seen_terms:
                    continue
                seen_terms.add(key)
                unique_terms.append(term)
            if not unique_terms:
                raise ValueError(f"unit {unit.name!r} has no unique terms")
            normalized_units.append(unit.model_copy(update={"terms": unique_terms}))

        self.units = normalized_units
        self.targets = list(dict.fromkeys(self.targets))
        return self


@cache
def query_understanding_response_format() -> dict[str, object]:
    """Return the provider's strict Structured Outputs declaration."""
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "query_understanding",
            "strict": True,
            "schema": QueryUnderstandingResult.model_json_schema(),
        },
    }
