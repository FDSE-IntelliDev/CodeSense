"""Pure QL contracts and bounded rendering for index probes."""

from __future__ import annotations

import math
from dataclasses import dataclass, field, fields, is_dataclass

from codesense.ql.frag import Element


@dataclass(frozen=True, slots=True)
class ProbeConfig:
    """Injectable output/work budgets; no disk configuration or language rules."""

    max_brief_terms: int = 24
    max_unlisted_query_terms: int = 6
    max_total_terms: int = 30
    example_max_df: int = 60
    example_min_icf: float = 0.40
    max_examples_per_term: int = 3
    max_base_candidates: int = 10
    max_graph_anchors: int = 5
    max_edges_scanned_per_dir: int = 200
    max_neighbors_per_group: int = 4
    max_total_neighbors: int = 32
    max_path_chars: int = 120
    max_rendered_chars: int = 10_000

    def __post_init__(self) -> None:
        """Reject invalid budgets before probing or rendering any index data."""
        for spec in fields(self):
            value = getattr(self, spec.name)
            if spec.name == "example_min_icf":
                valid = (
                    not isinstance(value, bool)
                    and isinstance(value, (int, float))
                    and math.isfinite(value)
                    and 0 <= value <= 1
                )
            else:
                valid = not isinstance(value, bool) and isinstance(value, int) and value >= 0
            if not valid:
                raise ValueError(f"invalid {spec.name}")
        if self.max_rendered_chars < 64 or self.max_path_chars < 3 or self.max_total_terms < 1:
            raise ValueError("rendered/path/term budgets are too small")


@dataclass(frozen=True, slots=True)
class ProbeTerm:
    value: str
    weight: float
    source: str = "literal"


@dataclass(frozen=True, slots=True)
class ProbeConcept:
    name: str
    role: str
    terms: tuple[ProbeTerm, ...]


@dataclass(frozen=True, slots=True)
class ProbeInput:
    query: str
    concepts: tuple[ProbeConcept, ...]
    target: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LandedSurface:
    target: str
    reason: str
    df: int
    icf_ratio: float


@dataclass(frozen=True, slots=True)
class TermProbe:
    value: str
    raw_df: int
    eligible_df: int
    eligible_icf: float
    status: str
    selectivity: str
    landed_surfaces: tuple[LandedSurface, ...] = ()
    examples: tuple[Element, ...] = ()


@dataclass(frozen=True, slots=True)
class ConceptProbe:
    name: str
    role: str
    hits: int
    kinds: tuple[tuple[str, int], ...]
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class BaseCandidatePreview:
    rank: int
    symbol_id: int
    kind: str
    name: str
    file: str
    score: float
    top_2_matched_terms: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class GraphEvidence:
    source: Element
    edge: str
    direction: str
    target: Element
    confidence: float
    in_probe_pool: bool


@dataclass(frozen=True, slots=True)
class AnchorGraphDigest:
    anchor: Element
    evidence: tuple[GraphEvidence, ...]
    hub_skipped: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ProbeReport:
    """An immutable audit report whose prompt text is finalized at construction."""

    terms: tuple[TermProbe, ...]
    unlisted_query_terms: tuple[TermProbe, ...]
    concepts: tuple[ConceptProbe, ...]
    base_preview: tuple[BaseCandidatePreview, ...]
    top20_kinds: tuple[tuple[str, int], ...]
    graph_digest: tuple[AnchorGraphDigest, ...]
    zero_hits: bool
    core_zero_hits: bool
    truncated: bool = False
    truncation_reasons: tuple[str, ...] = ()
    config: ProbeConfig = field(default_factory=ProbeConfig, repr=False)
    all_concepts_zero_hits: bool = False
    _prompt: str = field(default="", init=False, repr=False)

    def __post_init__(self) -> None:
        """Finalize truncation before search serializes the audit record."""
        body = "\n".join(_report_lines(self))
        reasons = list(self.truncation_reasons)
        if any(len(path) > self.config.max_path_chars for path in _report_paths(self)):
            reasons.append("paths")
        if len(body) > self.config.max_rendered_chars:
            reasons.append("rendered_chars")
        reasons = list(dict.fromkeys(reasons))
        if reasons:
            # The marker has reserved space even when the first line is huge.
            marker = "[Probe output truncated: " + ",".join(reasons) + "]"
            if len(marker) > self.config.max_rendered_chars // 2:
                marker = "[Probe output truncated: budgets]"
            available = self.config.max_rendered_chars - len(marker) - 1
            body = body[:available].rsplit("\n", 1)[0] if len(body) > available else body
            body += "\n" + marker
        object.__setattr__(self, "truncated", bool(reasons))
        object.__setattr__(self, "truncation_reasons", tuple(reasons))
        object.__setattr__(self, "_prompt", body)

    def render_for_prompt(self) -> str:
        """Return bounded text; repeated generation/repair cannot mutate audit state."""
        return self._prompt

    def to_dict(self) -> dict[str, object]:
        """JSON-compatible structured facts, without duplicate prompt text."""
        return {
            f.name: _audit_value(getattr(self, f.name))
            for f in fields(self)
            if not f.name.startswith("_")
        }


def _audit_value(value):
    """Serialize compact symbol identities, never full index Element objects.

    Element.modifiers is a frozenset and cannot pass ordinary json.dumps;
    signatures/docs also make audit records unnecessarily large. Convert
    before recursion so those fields are neither copied nor retained.
    """
    if isinstance(value, Element):
        return {
            "symbol_id": value.symbol_id,
            "kind": value.kind,
            "name": value.name,
            "file": value.file,
            "line": value.span[0],
            "container": value.container,
            "qualified_name": value.qualified_name,
            "language": value.language,
        }
    if is_dataclass(value):
        return {
            f.name: _audit_value(getattr(value, f.name))
            for f in fields(value)
            if not f.name.startswith("_")
        }
    if isinstance(value, (tuple, list)):
        return [_audit_value(item) for item in value]
    return value


def _short_path(path: str, config: ProbeConfig) -> str:
    """Shorten presentation only; structured audit identities retain full paths."""
    if len(path) > config.max_path_chars:
        left = (config.max_path_chars - 1) // 2
        path = path[:left] + "…" + path[-(config.max_path_chars - left - 1) :]
    return path


def _label(element: Element, config: ProbeConfig) -> str:
    return f"{element.kind}:{element.name}@{_short_path(element.file, config)}"


def _report_paths(report: ProbeReport):
    """Enumerate only the bounded paths actually rendered into the prompt."""
    for term in (*report.terms, *report.unlisted_query_terms):
        yield from (e.file for e in term.examples)
    yield from (item.file for item in report.base_preview)
    for digest in report.graph_digest:
        if digest.hub_skipped:
            yield digest.anchor.file
        for edge in digest.evidence:
            yield edge.source.file
            yield edge.target.file


def _report_lines(report: ProbeReport):
    """Render high-priority term facts before previews and lower-priority graph rows."""
    yield "Term Grounding (raw_df vs eligible_df; selectivity uses eligible coverage):"
    for heading, terms in (
        ("brief", report.terms),
        ("unlisted_query_terms", report.unlisted_query_terms),
    ):
        yield heading + ":"
        for term in terms:
            surfaces = ",".join(
                f"{s.target}({s.reason},df={s.df},icf={s.icf_ratio:.3f})"
                for s in term.landed_surfaces
            )
            samples = ",".join(_label(e, report.config) for e in term.examples)
            yield (
                f"{term.value}: {term.status}/{term.selectivity} raw_df={term.raw_df} "
                f"eligible_df={term.eligible_df} eligible_icf={term.eligible_icf:.3f} "
                f"landed=[{surfaces}] examples=[{samples}]"
            )
    yield "Concept Coverage / Mini-Base Preview:"
    for concept in report.concepts:
        yield (
            f"{concept.role}:{concept.name} hits={concept.hits} "
            f"kinds={dict(concept.kinds)} partial={concept.truncated}"
        )
    yield (
        f"zero_hits={report.zero_hits} core_zero_hits={report.core_zero_hits} "
        f"all_concepts_zero_hits={report.all_concepts_zero_hits} "
        f"top20_kinds={dict(report.top20_kinds)}"
    )
    for item in report.base_preview:
        yield (
            f"#{item.rank} {item.kind}:{item.name}@{_short_path(item.file, report.config)} "
            f"score={item.score:.4f} terms={item.top_2_matched_terms}"
        )
    yield "Index Graph Relation Evidence (missing edges are not proof of no relation):"
    for digest in report.graph_digest:
        if digest.hub_skipped:
            yield f"anchor {_label(digest.anchor, report.config)} hub_skipped={digest.hub_skipped}"
        for edge in digest.evidence:
            yield (
                f"{_label(edge.source, report.config)} --{edge.edge}--> "
                f"{_label(edge.target, report.config)} direction={edge.direction} "
                f"confidence={edge.confidence:.2f} in_probe_pool={edge.in_probe_pool}"
            )
