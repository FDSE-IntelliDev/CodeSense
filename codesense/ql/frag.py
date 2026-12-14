"""Code fragments and the elements they contain.

Only one kind of thing flows between operators: a `Frag`, an annotated
subgraph of the codebase. Design: ``docs/design/03-data-model.md``.

This module holds data and pure operations on it and does **no IO** -- no
database, no files, no config. Where fragments come from (the index, graph
traversal) is ``codesense.ql.store``'s job.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import ClassVar, TypeVar

__all__ = [
    "Edge",
    "EdgeKey",
    "Element",
    "Evidence",
    "Frag",
    "Path",
    "ParseDiagnostic",
    "UnitHit",
    "Verdict",
]

#: Deduplication key for edges: (source, target, kind). Edges of different
#: kinds between the same pair are independent.
EdgeKey = tuple[int, int, str]

_T = TypeVar("_T")


@dataclass(frozen=True, slots=True)
class ParseDiagnostic:
    """Language-neutral source quality evidence loaded from an index artifact."""

    file: str
    code: str
    span: tuple[int, int, int, int]
    message: str = ""


@dataclass(frozen=True, slots=True)
class Element:
    """One element of the codebase.

    ``frozen`` because elements travel between operators, and any in-place
    change would hand tampered data back upstream. Extra information belongs
    in `Evidence`, not on the element.
    """

    symbol_id: int
    name: str
    kind: str
    file: str
    span: tuple[int, int]
    signature: str = ""
    container: str = ""
    language: str = ""
    doc: str = ""
    modifiers: frozenset[str] = frozenset()
    qualified_name: str = ""
    parse_status: str = "complete"
    definition_line: int = 0


@dataclass(frozen=True, slots=True)
class Edge:
    """A directed relation between two elements.

    ``confidence`` and ``provenance`` are not decoration: dynamic dispatch,
    reflection and multiple implementations all make edges uncertain, so
    queries must be able to filter by confidence and results must be able to
    say where an edge came from.
    """

    source_id: int
    target_id: int
    kind: str
    site: tuple[int, int] | None = None
    confidence: float = 1.0
    provenance: str = ""

    @property
    def key(self) -> EdgeKey:
        return (self.source_id, self.target_id, self.kind)


@dataclass(frozen=True, slots=True)
class Path:
    """One path. Stores symbol ids only; the elements live in `Frag.nodes`.

    Otherwise a single element would be duplicated across hundreds of paths.
    """

    nodes: tuple[int, ...]
    edges: tuple[Edge, ...]

    def __len__(self) -> int:
        return len(self.edges)


@dataclass(frozen=True, slots=True)
class UnitHit:
    """One piece of evidence that a unit was satisfied.

    ``signal`` records which kind of signal did it. A unit can be satisfied
    by lexical matching, annotations, structural position, modifiers or
    semantic similarity, and lexical is the weakest of them.
    """

    unit: str
    signal: str
    detail: str
    field: str = ""
    score: float = 1.0
    span: tuple[int, int] | None = None
    # Runtime scoring provenance; appended to preserve positional span callers.
    term_weights: tuple[tuple[str, float], ...] = ()
    # Match/origin provenance retained at runtime for evidence-aware pool selection.
    match_reason: str = ""
    origin_symbol_id: int | None = None
    query_term: str = ""
    projected: bool = False

    def __post_init__(self) -> None:
        """Restore nested tuples after JSON decoding so evidence stays hashable."""
        object.__setattr__(
            self, "term_weights", tuple((token, weight) for token, weight in self.term_weights)
        )

    @property
    def core_key(
        self,
    ) -> tuple[str, str, str, str, float, tuple[int, int] | None, tuple[tuple[str, float], ...]]:
        """Legacy 7-field deduplication identity independent of runtime provenance."""
        return (
            self.unit,
            self.signal,
            self.detail,
            self.field,
            self.score,
            self.span,
            self.term_weights,
        )

    @property
    def is_structural(self) -> bool:
        """Signal identity is independent of arbitrary query-unit names."""
        return self.signal in {"structural", "coherence", "boost"} or self.signal.startswith(
            "boost:"
        )


@dataclass(frozen=True, slots=True)
class Verdict:
    """One verdict, such as `intent`'s LLM judgement. A reason is mandatory."""

    source: str
    label: str
    reason: str = ""
    score: float = 1.0


@dataclass(frozen=True, slots=True)
class Evidence:
    """Why this element is in the result.

    Three constraints (``docs/design/03-data-model.md``):

    1. Append only, never overwrite -- explainability comes from the whole
       causal chain.
    2. Takes no part in equality, or ``a | a != a``. Enforced by `Frag.__eq__`.
    3. Must be serialisable -- it gets written out for people to inspect later.
    """

    unit_hits: tuple[UnitHit, ...] = ()
    verdicts: tuple[Verdict, ...] = ()

    #: Signal used by the summary evidence the `unit` operator appends. It
    #: carries the total after the unit's `combine` strategy has been applied
    #: and is the **authoritative** score for that unit.
    COMBINED: ClassVar[str] = "combined"

    @property
    def scores(self) -> Mapping[str, float]:
        """Scores per unit. Derived, never set directly.

        A ``combined`` summary wins over a unit's raw base signals. Structural
        increments remain additive even when a later branch reuses the same
        unit name; they are not part of that unit's combine strategy.
        """
        base, structural = self.score_channels()
        for unit, score in structural.items():
            base[unit] = base.get(unit, 0.0) + score
        return MappingProxyType(base)

    def score_channels(self) -> tuple[dict[str, float], dict[str, float]]:
        """Separate combined base scores and additive structural increments.

        Branch merges and projections may bring a lexical unit into the same
        name as an earlier structural channel. Its combined summary must not
        hide that increment, nor should lexical tokens bypass deduplication.
        Returned dictionaries are derived copies, never mutable evidence.
        """
        combined: dict[str, float] = {}
        raw: dict[str, float] = {}
        structural: dict[str, float] = {}
        structural_witnesses: dict[tuple[str, str, str, str], float] = {}
        for hit in self.unit_hits:
            if hit.is_structural:
                # The same witness may arrive through differently scaled paths.
                # Retain its strongest contribution, keeping the full trail.
                key = (hit.unit, hit.signal, hit.detail, hit.field)
                previous = structural_witnesses.get(key)
                if previous is None or hit.score > previous:
                    structural_witnesses[key] = hit.score
            elif hit.signal == self.COMBINED:
                combined[hit.unit] = max(combined.get(hit.unit, 0.0), hit.score)
            else:
                raw[hit.unit] = raw.get(hit.unit, 0.0) + hit.score
        for (unit, _, _, _), score in structural_witnesses.items():
            structural[unit] = structural.get(unit, 0.0) + score
        return {**raw, **combined}, structural

    def merge(self, other: Evidence) -> Evidence:
        """Merge two sets of evidence, order-preserving and deduplicated.

        Intersection must call this: when an element satisfies both sides,
        **both reasons have to survive**.
        """
        return Evidence(
            unit_hits=_dedup_unit_hits(self.unit_hits + other.unit_hits),
            verdicts=_dedup(self.verdicts + other.verdicts),
        )


def _provenance_priority(hit: UnitHit) -> tuple[bool, bool, bool]:
    """Prefer direct, exact, origin-tagged provenance when core hit fields collide."""
    return (
        hit.projected,
        hit.match_reason != "exact",
        hit.origin_symbol_id is None,
    )


def _dedup_unit_hits(items: tuple[UnitHit, ...]) -> tuple[UnitHit, ...]:
    """Deduplicate by legacy core fields while retaining the strongest direct provenance.

    Keeping the exact 7-field core key preserves historical ranking scores,
    cross-unit deduplication, and `_why` ordering bit-for-bit, while ensuring a
    projected copy never masks a direct match on the same symbol regardless of
    merge order.
    """
    positions: dict[
        tuple[str, str, str, str, float, tuple[int, int] | None, tuple[tuple[str, float], ...]],
        int,
    ] = {}
    out: list[UnitHit] = []
    for item in items:
        key = item.core_key
        pos = positions.get(key)
        if pos is None:
            positions[key] = len(out)
            out.append(item)
        elif _provenance_priority(item) < _provenance_priority(out[pos]):
            out[pos] = item
    return tuple(out)


def _dedup(items: tuple[_T, ...]) -> tuple[_T, ...]:
    """Order-preserving deduplication. Evidence items are frozen and hashable."""
    seen: set[_T] = set()
    out: list[_T] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return tuple(out)


@dataclass(frozen=True, slots=True, eq=False)
class Frag:
    """A fragment of the codebase: nodes, the edges among them, and the
    evidence for each node.

    The only type flowing between operators; every operator is
    ``Frag -> Frag``.

    Equality considers **nodes and edges only**, not evidence or path
    witnesses, or ``a | a != a``. Fragments are unhashable -- they are
    containers and have no business being dictionary keys.
    """

    nodes: Mapping[int, Element] = field(default_factory=dict)
    edges: Mapping[EdgeKey, Edge] = field(default_factory=dict)
    evidence: Mapping[int, Evidence] = field(default_factory=dict)
    witnesses: tuple[Path, ...] = ()

    __hash__ = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        # Freeze the mappings: frozen blocks rebinding, not mutation.
        object.__setattr__(self, "nodes", MappingProxyType(dict(self.nodes)))
        object.__setattr__(self, "edges", MappingProxyType(dict(self.edges)))
        object.__setattr__(self, "evidence", MappingProxyType(dict(self.evidence)))
        dangling = {
            side for key in self.edges for side in (key[0], key[1]) if side not in self.nodes
        }
        if dangling:
            raise ValueError(f"edges point at nodes outside the fragment: {sorted(dangling)}")

    # ---- basics ----

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Frag):
            return NotImplemented
        return dict(self.nodes) == dict(other.nodes) and dict(self.edges) == dict(other.edges)

    def __len__(self) -> int:
        return len(self.nodes)

    def __iter__(self) -> Iterator[Element]:
        return iter(self.nodes.values())

    def __contains__(self, symbol_id: object) -> bool:
        return symbol_id in self.nodes

    def __bool__(self) -> bool:
        return bool(self.nodes)

    def evidence_for(self, symbol_id: int) -> Evidence:
        """Evidence for one node; an empty `Evidence` if there is none."""
        return self.evidence.get(symbol_id, Evidence())

    # ---- fragment algebra ----

    def __or__(self, other: Frag) -> Frag:
        """Union: nodes, edges and evidence all merge."""
        return Frag(
            nodes={**self.nodes, **other.nodes},
            edges={**self.edges, **other.edges},
            evidence=_merge_evidence(self.evidence, other.evidence),
            witnesses=_dedup(self.witnesses + other.witnesses),
        )

    def __and__(self, other: Frag) -> Frag:
        """Intersection: nodes intersect, edges survive if both ends do, and
        **evidence merges**.

        The evidence merge is the easiest part to miss, and missing it
        produces results containing elements nobody can explain.
        """
        kept = self.nodes.keys() & other.nodes.keys()
        return _induced(
            nodes={sid: self.nodes[sid] for sid in kept},
            edges={**self.edges, **other.edges},
            evidence=_merge_evidence(self.evidence, other.evidence),
            witnesses=self.witnesses + other.witnesses,
        )

    def __sub__(self, other: Frag) -> Frag:
        """Difference: drop other's nodes and their edges, keep self's evidence."""
        kept = self.nodes.keys() - other.nodes.keys()
        return _induced(
            nodes={sid: self.nodes[sid] for sid in kept},
            edges=self.edges,
            evidence=self.evidence,
            witnesses=self.witnesses,
        )

    # ---- projections ----

    def induced(self, symbol_ids: Iterable[int]) -> Frag:
        """The subgraph induced by a subset of nodes."""
        kept = {sid for sid in symbol_ids if sid in self.nodes}
        return _induced(
            nodes={sid: self.nodes[sid] for sid in kept},
            edges=self.edges,
            evidence=self.evidence,
            witnesses=self.witnesses,
        )

    def roots(self) -> Frag:
        """Nodes with in-degree zero: path starts, nothing points at them."""
        has_incoming = {key[1] for key in self.edges}
        return self.induced(self.nodes.keys() - has_incoming)

    def leaves(self) -> Frag:
        """Nodes with out-degree zero: path ends, they point at nothing."""
        has_outgoing = {key[0] for key in self.edges}
        return self.induced(self.nodes.keys() - has_outgoing)

    def only_nodes(self) -> Frag:
        """Drop edges and witnesses, degrading to a plain set of nodes.

        An escape hatch: one line back to set semantics when the fragment
        structure is in the way.
        """
        return Frag(nodes=self.nodes, evidence=self.evidence)


def _merge_evidence(
    left: Mapping[int, Evidence], right: Mapping[int, Evidence]
) -> dict[int, Evidence]:
    merged = dict(left)
    for symbol_id, ev in right.items():
        existing = merged.get(symbol_id)
        merged[symbol_id] = ev if existing is None else existing.merge(ev)
    return merged


def _induced(
    *,
    nodes: Mapping[int, Element],
    edges: Mapping[EdgeKey, Edge],
    evidence: Mapping[int, Evidence],
    witnesses: tuple[Path, ...],
) -> Frag:
    """Trim dangling edges and paths so `Frag`'s invariant holds."""
    kept_edges = {key: edge for key, edge in edges.items() if key[0] in nodes and key[1] in nodes}
    kept_paths = tuple(p for p in witnesses if all(n in nodes for n in p.nodes))
    return Frag(
        nodes=nodes,
        edges=kept_edges,
        evidence={sid: ev for sid, ev in evidence.items() if sid in nodes},
        witnesses=_dedup(kept_paths),
    )
