"""File-local lexical binding lookup for Python use facts."""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Literal

from codesense.lang.base import BindingFact, Declaration, DeclarationKey, ScanDiagnostic, ScopeFact

__all__ = ["BindingLookup", "PythonScopes"]

_CALLABLE_SCOPES = {"function", "lambda"}
_DIRECTIVES = {"global", "nonlocal"}
_Position = tuple[int, int]


@dataclass(frozen=True, slots=True)
class BindingLookup:
    """Lookup result, distinguishing absence from an unresolved shadow.

    A found fact can still have an empty target, as with parameters and
    assignments of unknown values. Builtin fallback requires a missing name.
    Candidates retain known alternatives without asserting a resolved binding.
    """

    status: Literal["found", "missing", "uncertain"] = "missing"
    binding: BindingFact | None = None
    candidates: tuple[BindingFact, ...] = ()


@dataclass(frozen=True, slots=True)
class _Bindings:
    positions: tuple[_Position, ...]
    facts: tuple[BindingFact, ...]

    def before(self, position: _Position) -> tuple[_Position, BindingFact] | None:
        """Select the most recent completed binding at this evaluation point."""
        index = bisect_right(self.positions, position) - 1
        if index < 0:
            return None
        return self.positions[index], self.facts[index]


class PythonScopes:
    """Resolve binding sites in a single file using scanner facts.

    Scopes are passed as evaluation environments. For example, a method
    decorator starts in the class scope and a method body starts in the
    function scope. Crossing a function or lambda boundary defers lookup
    in its ancestors, where only a unique unconditional binding can be
    selected without assuming when the callable runs.
    """

    def __init__(
        self,
        scopes: Iterable[ScopeFact],
        bindings: Iterable[BindingFact],
        declarations: Iterable[Declaration] = (),
        *,
        diagnostics: Iterable[ScanDiagnostic] = (),
    ) -> None:
        """Index scope ancestry, directives and binding completion positions."""
        self._scopes = {scope.scope_id: scope for scope in scopes}
        self._first_errors = self._scope_errors(diagnostics)
        completion = {}
        for declaration in declarations:
            span = declaration.definition_span
            if span is not None:
                key = DeclarationKey(declaration.qualified_name, span.line, span.column)
                completion[key] = (declaration.end_line, declaration.end_column)

        facts = tuple(bindings)
        self._directives = {
            (fact.scope_id, fact.name): fact.kind for fact in facts if fact.kind in _DIRECTIVES
        }
        local_names = {(fact.scope_id, fact.name) for fact in facts if fact.kind not in _DIRECTIVES}
        conditional_scopes = {
            _definition_scope_id(fact.owner)
            for fact in facts
            if fact.kind == "declaration" and fact.owner is not None and fact.conditional
        }
        grouped: dict[tuple[str, str], list[tuple[_Position, BindingFact]]] = defaultdict(list)
        for fact in facts:
            key = fact.scope_id, fact.name
            if fact.kind in _DIRECTIVES:
                continue
            # A declaration binds only once its header and body have finished
            # evaluating. Indexed assignments bind after evaluating the RHS.
            position = fact.span.end_line, fact.span.end_column
            if fact.kind == "declaration" or (fact.kind == "assignment" and fact.target):
                position = max(position, completion.get(fact.owner, position))
            grouped[key].append((position, fact))

            # A class suite runs in the enclosing block. Writes through its
            # directives can affect later uses that never visit this class.
            scope = self._scopes.get(fact.scope_id)
            directive = self._directives.get(key)
            if scope is not None and scope.kind == "class" and directive:
                destination = self._class_write_destination(
                    scope, fact.name, directive, local_names, conditional_scopes
                )
                if destination is not None:
                    destination_id, conditional = destination
                    # An indexed class assignment's declaration describes a
                    # lexical field, not the value stored in another namespace.
                    target = "" if fact.kind == "assignment" else fact.target
                    projected = replace(
                        fact, target=target, conditional=fact.conditional or conditional
                    )
                    grouped[destination_id, fact.name].append((position, projected))

        self._bindings: dict[tuple[str, str], _Bindings] = {}
        for key, entries in grouped.items():
            entries.sort(key=lambda item: item[0])
            self._bindings[key] = _Bindings(
                tuple(position for position, _ in entries),
                tuple(fact for _, fact in entries),
            )

    def definition_environment(self, key: DeclarationKey) -> str | None:
        """Return the enclosing scope that evaluates this definition's header."""
        scope = self._scopes.get(_definition_scope_id(key))
        return scope.parent_id if scope is not None else None

    def lookup(
        self, name: str, *, scope_id: str, line: int, column: int = 0, allow_forward: bool = True
    ) -> BindingLookup:
        """Resolve a name in the scope that evaluates a use.

        Ordinary body uses may identify a unique later ancestor binding.
        Definition-time checks can disable forward lookup. A possible future
        binding then counts as uncertain rather than proving builtin fallback.
        """
        scope = self._scopes.get(scope_id)
        position = line, column
        deferred = False
        mode = "lexical"
        while scope is not None:
            is_callable = scope.kind in _CALLABLE_SCOPES
            parent = self._scopes.get(scope.parent_id)
            if (mode == "global" and scope.kind != "module") or (
                scope.kind == "class" and scope.scope_id != scope_id
            ):
                deferred = deferred or (is_callable and scope.deferred is not False)
                scope = parent
                continue
            if mode == "nonlocal" and scope.kind == "module":
                return BindingLookup("uncertain")
            error = self._first_errors.get(scope.scope_id)
            if error is not None and (is_callable or error <= position):
                return BindingLookup("uncertain")

            key = scope.scope_id, name
            directive = self._directives.get(key) if scope.kind != "module" else None
            records = self._bindings.get(key)
            wildcard = self._bindings.get((scope.scope_id, "*"))
            if mode != "nonlocal" or directive != "global":
                # Writes through a nonlocal directive can change the captured
                # value even though this scope does not own the closure cell.
                result = self._select(records, wildcard, position, deferred, allow_forward)
                if result.binding is not None and result.binding.kind == "deletion":
                    if deferred or mode == "nonlocal" or directive == "nonlocal":
                        return BindingLookup("uncertain")
                    if scope.kind == "module" or directive == "global":
                        return BindingLookup()
                    if is_callable:
                        return BindingLookup("uncertain")
                    # A removed class entry falls through to the module.
                elif result.status != "missing":
                    return result
            if directive == "global" and mode != "nonlocal":
                mode = "global"
            elif directive == "nonlocal":
                mode = "nonlocal"
            elif is_callable and not directive and records is not None:
                # Python reserves a local name throughout its entire code block.
                return BindingLookup("uncertain")
            elif scope.kind == "class" and records is not None:
                # Class locals that are not set yet fall back to the module.
                mode = "global"
            deferred = deferred or (is_callable and scope.deferred is not False)
            scope = parent
        return BindingLookup(
            "uncertain" if mode == "nonlocal" or scope_id not in self._scopes else "missing"
        )

    def _class_write_destination(
        self,
        scope: ScopeFact,
        name: str,
        directive: str,
        local_names: set[tuple[str, str]],
        conditional_scopes: set[str],
    ) -> tuple[str, bool] | None:
        """Find a class directive's namespace and whether its write might be bypassed."""
        conditional = scope.scope_id in conditional_scopes
        parent = self._scopes.get(scope.parent_id)
        while parent is not None:
            if parent.kind == "module":
                return (parent.scope_id, conditional) if directive == "global" else None
            if parent.kind in _CALLABLE_SCOPES:
                key = parent.scope_id, name
                if directive == "nonlocal" and key in local_names and key not in self._directives:
                    return parent.scope_id, conditional
                # A caller may run this class suite zero or multiple times.
                conditional = True
            conditional = conditional or parent.scope_id in conditional_scopes
            parent = self._scopes.get(parent.parent_id)
        return None

    def _scope_errors(self, diagnostics: Iterable[ScanDiagnostic]) -> dict[str, _Position]:
        """Assign each parse error to the innermost scope without guessing its bindings."""
        positions = sorted((item.span.line, item.span.column) for item in diagnostics)
        if not positions:
            return {}

        # Visit scopes once in source order. The active stack retains lexical
        # ancestors so a damaged method cannot hide bindings in its siblings.
        ordered = sorted(
            self._scopes.values(),
            key=lambda scope: (
                scope.span.line,
                scope.span.column,
                -scope.span.end_line,
                -scope.span.end_column,
            ),
        )
        active: list[ScopeFact] = []
        index = 0
        errors = {}
        for position in positions:
            while index < len(ordered):
                scope = ordered[index]
                if (scope.span.line, scope.span.column) > position:
                    break
                while active and active[-1].scope_id != scope.parent_id:
                    active.pop()
                active.append(scope)
                index += 1
            while active and (active[-1].span.end_line, active[-1].span.end_column) <= position:
                active.pop()
            scope_id = active[-1].scope_id if active else "module"
            errors.setdefault(scope_id, position)
        return errors

    @staticmethod
    def _select(
        records: _Bindings | None,
        wildcard: _Bindings | None,
        position: _Position,
        deferred: bool,
        allow_forward: bool,
    ) -> BindingLookup:
        """Use chronological visibility eagerly and uniqueness for deferred ancestors."""
        if deferred:
            if wildcard is not None:
                return BindingLookup("uncertain")
            if records is not None and len(records.facts) > 1:
                return BindingLookup(
                    "uncertain", candidates=tuple(fact for fact in records.facts if fact.target)
                )
            if records is not None and not allow_forward and records.positions[0] > position:
                return BindingLookup("uncertain")
            fact = records.facts[0] if records is not None else None
        else:
            latest = records.before(position) if records is not None else None
            star = wildcard.before(position) if wildcard is not None else None
            if star is not None and (latest is None or star[0] >= latest[0]):
                return BindingLookup("uncertain")
            fact = latest[1] if latest is not None else None
        if fact is None:
            return BindingLookup("missing")
        if fact.conditional:
            return BindingLookup("uncertain", candidates=(fact,) if fact.target else ())
        return BindingLookup("found", fact)


def _definition_scope_id(key: DeclarationKey) -> str:
    """Rebuild the scanner's lexical scope ID from its definition key."""
    return f"{key.lexical_name}@{key.definition_line}:{key.definition_column}"
