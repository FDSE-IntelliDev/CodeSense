"""Rendering an execution plan as a readable, editable, runnable script.

Chapter 06 argues the **artifact should be a script rather than a JSON
plan**: in research work "change one line and retry" happens constantly, and
a script can be breakpointed, have a line commented out to see the
difference, and be edited by hand before rerunning.

So `Plan` is the internal representation and the script is what ships. The
two must be equivalent -- `tests/unit/ql/compile/test_emit.py` actually runs
the emitted script and asserts it returns what executing the `Plan` returns.

Comments explain **why the steps are ordered this way**, never what the
operators mean; that belongs to chapter 05.
"""

from __future__ import annotations

import builtins
import keyword
import textwrap
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from codesense.ql.compile.plan import (
    Boost,
    Cohere,
    EvalUnit,
    Intent,
    Narrow,
    Plan,
    ProjectTarget,
    ResolveResultRelation,
    Step,
)
from codesense.ql.compile.relation_endpoints import is_legacy_relation
from codesense.ql.compile.spec import QuerySpec
from codesense.ql.satisfiers.lexical import AnnotationSatisfier, LexicalSatisfier, ModifierSatisfier
from codesense.ql.unit import QueryUnit, Term

__all__ = ["to_script"]

_HEADER = '''"""{title}

compiled from: {query}
index: {index}
"""
from codesense.ql.compile import Intent
from codesense.ql.fields import IndexField
from codesense.ql.compile.relation_endpoints import relation_destinations, resolve_result_endpoint
from codesense.ql.operators import (
    cohere, eval_unit, intent, low_priority_kind_multipliers,
    project, rank_score, reach, score_of, top,
)
from codesense.ql.satisfiers import AnnotationSatisfier, LexicalSatisfier, ModifierSatisfier
from codesense.ql.unit import QueryUnit, Term
'''

_ORCHESTRATION_NAMES = frozenset(
    (
        "answer",
        "boosted",
        "boosted_frag",
        "ctx",
        "frag",
        "kind_weights",
        "near",
        "preferred",
        "target_boosted",
        "target_source",
    )
)
_IMPORTED_NAMES = frozenset(
    (
        "AnnotationSatisfier",
        "Intent",
        "IndexField",
        "LexicalSatisfier",
        "ModifierSatisfier",
        "QueryUnit",
        "Term",
        "eval_unit",
        "cohere",
        "low_priority_kind_multipliers",
        "rank_score",
        "intent",
        "project",
        "reach",
        "relation_destinations",
        "resolve_result_endpoint",
        "score_of",
        "top",
    )
)
_RESERVED_NAMES = frozenset(
    unicodedata.normalize("NFKC", name)
    for name in (
        *dir(builtins),
        *keyword.kwlist,
        *keyword.softkwlist,
        *_ORCHESTRATION_NAMES,
        *_IMPORTED_NAMES,
    )
)


@dataclass(frozen=True, slots=True)
class _Identifiers:
    """One globally allocated namespace for an emitted script."""

    units: Mapping[str, str]
    matches: Mapping[str, str]


def to_script(plan: Plan, spec: QuerySpec, *, index: str = "<unrecorded>") -> str:
    """Render to a script.

    ``index`` goes in the header: the same script gives different results on
    a different index, and without it nothing is reproducible.
    """
    identifiers = _allocate_identifiers(plan)
    lines = [
        _HEADER.format(
            title=spec.query or "query",
            query=spec.query or "(unrecorded)",
            index=index,
        )
    ]
    lines.append("\n# -- query units " + "-" * 46)
    for step in plan.steps:
        if isinstance(step, EvalUnit):
            lines.append(_unit_source(step.unit, identifiers.units[step.unit.name]))

    lines.append("\n# -- orchestration " + "-" * 44)
    for why in plan.reasoning:
        lines.append(_comment(why))
    lines.append("")

    body: list[str] = ["boosted = set()"]
    for step in plan.steps:
        rendered = _step_source(step, identifiers)
        if rendered:
            body.append(rendered)
    lines.append("\n".join(body))
    lines.append("\nanswer = frag")
    lines.append(
        "\n# Equivalent to the `Plan` -- tests/unit/ql/compile/test_emit.py runs\n"
        "# this script and asserts both return the same result."
    )
    return "\n".join(lines).rstrip() + "\n"


def _comment(text: str, width: int = 76) -> str:
    return "\n".join(f"# {line}" for line in textwrap.wrap(text, width) or [""])


def _unit_source(unit: QueryUnit, identifier: str) -> str:
    parts = [f"{identifier} = QueryUnit(\n    {unit.name!r},"]
    if unit.concept:
        parts.append(f'    concept="{_escape(unit.concept)}",')
    parts.append("    satisfiers=(")
    for satisfier in unit.satisfiers:
        parts.append(_satisfier_source(satisfier))
    parts.append("    ),")
    if unit.combine != "noisy_or":
        parts.append(f"    combine={unit.combine!r},")
    parts.append(")")
    return "\n".join(parts)


def _satisfier_source(satisfier: object) -> str:
    if isinstance(satisfier, LexicalSatisfier):
        terms = ", ".join(_term_source(t) for t in satisfier.terms)
        fields = ""
        if satisfier.fields is not None:
            field_names = ", ".join(f"IndexField({str(f)!r})" for f in satisfier.fields)
            fields = f", fields=({field_names},)" if field_names else ", fields=()"
        return _wrap(f"LexicalSatisfier(terms=({terms},), weight={satisfier.weight!r}{fields}),")
    if isinstance(satisfier, AnnotationSatisfier):
        names = ", ".join(f'"{n}"' for n in satisfier.names)
        units = ", ".join(_term_source(t) for t in satisfier.units)
        args = []
        if units:
            args.append(f"units=({units},)")
        if names:
            args.append(f"names=({names},)")
        return _wrap(f"AnnotationSatisfier({', '.join(args)}, weight={satisfier.weight!r}),")
    if isinstance(satisfier, ModifierSatisfier):
        mods = ", ".join(f'"{m}"' for m in satisfier.modifiers)
        return _wrap(f"ModifierSatisfier(modifiers=({mods},), weight={satisfier.weight!r}),")
    return _wrap(f"{satisfier!r},")


def _term_source(term: Term) -> str:
    """Retain the full typed term contract and round-trippable float weights."""
    args = [f'"{_escape(term.value)}"']
    if term.source != "literal":
        args.append(f"source={term.source!r}")
    if term.weight != 1.0:
        args.append(f"weight={term.weight!r}")
    if term.reason:
        args.append(f"reason={term.reason!r}")
    return f"Term({', '.join(args)})"


def _wrap(text: str, indent: str = "        ") -> str:
    """Indent a constructor expression without splitting Python literals.

    Prose word wrapping can break a quoted term/reason into invalid Python;
    a longer executable expression preserves the actual typed contract.
    """
    return indent + text


def _step_source(step: Step, identifiers: _Identifiers) -> str:
    if isinstance(step, EvalUnit):
        name = identifiers.units[step.unit.name]
        matches = identifiers.matches[step.unit.name]
        if step.seed:
            return f"{matches} = eval_unit({name}, ctx)\nfrag = {matches}"
        # Union, not intersection -- units land on different elements
        return f"{matches} = eval_unit({name}, ctx)\nfrag = frag | {matches}"
    if isinstance(step, Cohere):
        # Canonical coherence writes real evidence; explicit Boost is separate.
        return "\n".join(
            [
                f"# structural coherence: top {step.seeds} as seeds, "
                f"{step.hops[0]}-{step.hops[1]} hops out",
                f"frag = cohere(frag, ctx, seeds={step.seeds}, "
                f"edge={step.edge!r}, hops={step.hops!r})",
            ]
        )

    if isinstance(step, Boost):
        relation = "<->" if is_legacy_relation(step.edge) else "->"
        return (
            f"# graph constraint: {step.src_name} {relation} {step.dst_name} "
            f"(statistically validated)\n"
            f"boosted |= relation_destinations(\n"
            f"    {identifiers.matches[step.src_name]}, "
            f"{identifiers.matches[step.dst_name]}, ctx,\n"
            f"    edge={step.edge!r}, hops={step.hops!r},\n"
            f") & set(frag.nodes)"
        )
    if isinstance(step, ResolveResultRelation):
        anchor = identifiers.matches[step.unit]
        if "imports" in step.edge:
            return (
                f"frag = resolve_result_endpoint(\n"
                f"    {anchor}, ctx, result_side={step.result_side!r}, edge={step.edge!r},\n)\n"
                f"boosted_frag = resolve_result_endpoint(\n"
                f"    {anchor}.induced(boosted), ctx, result_side={step.result_side!r}, "
                f"edge={step.edge!r},\n)\n"
                f"boosted = set(boosted_frag.nodes)"
            )
        return (
            f"frag = project(\n"
            f'    {anchor}, ctx, edge={step.edge!r}, direction="{step.direction}",\n'
            f")\n"
            f"boosted_frag = project(\n"
            f"    {anchor}.induced(boosted), ctx, edge={step.edge!r}, "
            f'direction="{step.direction}",\n'
            f")\n"
            f"boosted = set(boosted_frag.nodes)"
        )
    if isinstance(step, Narrow):
        if not step.limit:
            return ""
        lines = [f"kind_weights = low_priority_kind_multipliers(ctx, {step.target!r})"]
        multiplier = "(1 + 0.6 * (s in boosted))"
        if step.kind:
            lines.append(
                f"# kind is a preference, not a filter: the model's kinds are\n"
                f"# unreliable and hard filtering would delete the answers\n"
                f"preferred = {{s for s, e in frag.nodes.items() if e.kind in {list(step.kind)!r}}}"
            )
            multiplier += " * (1 + 0.3 * (s in preferred))"
        lines.append(
            f"frag = frag.induced(sorted(\n"
            f"    frag.nodes,\n"
            f"    key=lambda s: (-rank_score(frag, s,\n"
            f"        dedup_cross_unit=ctx.dedup_cross_unit_terms,\n"
            f"        kind_multipliers=kind_weights) * {multiplier}, s),\n"
            f")[:{step.limit}])"
        )
        return "\n".join(lines)
    if isinstance(step, Intent):
        return (
            f'frag = intent(frag, "{_escape(step.concept)}", ctx,\n'
            f"              threshold={step.threshold:g}, max_items={step.max_items})"
        )
    if isinstance(step, ProjectTarget):
        direct = tuple(kind for kind in step.target if kind != "file")
        if "file" not in step.target:
            return (
                f"frag = frag.induced(s for s, e in frag.nodes.items() if e.kind in {direct!r})\n"
                f"boosted &= set(frag.nodes)"
            )
        return (
            f"target_source = frag\n"
            f"target_boosted = target_source.induced(boosted)\n"
            f"frag = target_source.induced(\n"
            f"    s for s, e in target_source.nodes.items() if e.kind in {direct!r}\n"
            f') | project(target_source, ctx, edge="in_file", kind="file", include_self=True)\n'
            f"boosted = set((target_boosted.induced(\n"
            f"    s for s, e in target_boosted.nodes.items() if e.kind in {direct!r}\n"
            f') | project(target_boosted, ctx, edge="in_file", kind="file", '
            f"include_self=True)).nodes)"
        )
    return f"# unknown step: {step.label}"


def _allocate_identifiers(plan: Plan) -> _Identifiers:
    """Allocate all unit and cache names together, once and deterministically."""
    unit_names = tuple(
        dict.fromkeys(step.unit.name for step in plan.steps if isinstance(step, EvalUnit))
    )
    used = set(_RESERVED_NAMES)
    units = {name: _claim_identifier(_identifier_base(name), used) for name in unit_names}
    matches = {name: _claim_identifier(f"{units[name]}_matches", used) for name in unit_names}
    return _Identifiers(units=units, matches=matches)


def _identifier_base(name: str) -> str:
    """Keep readable Unicode identifiers while replacing punctuation safely."""
    normalized = unicodedata.normalize("NFKC", name)
    cleaned = "".join(ch if ch == "_" or ch.isalnum() else "_" for ch in normalized) or "unit"
    if cleaned[:1].isdigit():
        cleaned = f"unit_{cleaned}"
    if not cleaned.isidentifier():
        cleaned = "".join(
            ch if ch.isascii() and (ch.isalnum() or ch == "_") else "_" for ch in cleaned
        )
    return cleaned if cleaned.isidentifier() else "unit"


def _claim_identifier(base: str, used: set[str]) -> str:
    """Reserve one unique name in the script's shared global namespace."""
    normalized = unicodedata.normalize("NFKC", base)
    candidate = normalized
    suffix = 2
    while candidate in used:
        candidate = f"{normalized}_{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def script_of(plan: Plan, spec: QuerySpec, index: str = "<unrecorded>") -> Sequence[str]:
    """Return lines, so tests can assert on them individually."""
    return to_script(plan, spec, index=index).splitlines()
