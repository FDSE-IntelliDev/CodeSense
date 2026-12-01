"""Derive Python-only static graph facts without a global name fallback."""

from __future__ import annotations

from collections import defaultdict

from codesense.lang.base import (
    DeclarationKey,
    IndexedDeclaration,
    RelationBatch,
    RelationContext,
    RelationDiagnostics,
    RelationFact,
)
from codesense.lang.python.bindings import PythonBindings

__all__ = ["derive_python_graph"]

_CALLABLES = {"class", "function", "method"}


def _key(indexed: IndexedDeclaration) -> DeclarationKey:
    """Use definition identity rather than a potentially shared lexical name."""
    declaration = indexed.declaration
    span = declaration.definition_span
    return DeclarationKey(
        declaration.qualified_name or declaration.name,
        span.line if span else declaration.line,
        span.column if span else declaration.column,
    )


def _scope(key: DeclarationKey) -> str:
    """Use the same source-position scope identity as the scanner and binder."""
    return f"{key.lexical_name}@{key.definition_line}:{key.definition_column}"


class _PythonGraph:
    """Share project lookup and exact lexical ownership across relation passes."""

    def __init__(self, context: RelationContext) -> None:
        self.context = context
        self.bindings = PythonBindings(context)
        self.declarations = {d.symbol_id: d for d in context.declarations}
        self.identities = {(d.file, _key(d)): d.symbol_id for d in context.declarations}
        self.owners = {
            (d.file, _scope(_key(d))): d.symbol_id
            for d in context.declarations
            if d.declaration.kind in _CALLABLES
        }
        self.facts: list[RelationFact] = []
        self.counts = {"unresolved": 0, "ambiguous": 0, "skipped": 0}
        self.parents: dict[int, int] = {}
        self.bases: dict[int, list[int]] = defaultdict(list)
        self.methods: dict[tuple[int, str], list[int]] = defaultdict(list)

    def emit(self, source, target, kind, site=None, confidence=1.0, provenance="python_lexical"):
        """Reject self edges before the common validator, retaining their diagnostic."""
        if source == target:
            self.counts["skipped"] += 1
            return False
        self.facts.append(RelationFact(source, target, kind, site, confidence, provenance))
        return True

    def broad(self, source, target, kind, site, confidence, provenance):
        """Calls and imports carry exactly the same broad reference evidence."""
        if self.emit(source, target, kind, site, confidence, provenance) and kind != "references":
            self.emit(source, target, "references", site, confidence, provenance)

    def containment(self):
        """Resolve owners by file and scope position, including repeated declarations."""
        for file in self.context.files:
            scopes = {s.scope_id: s for s in file.scan.scopes}
            target_scopes = {
                fact.owner: fact.scope_id
                for fact in file.scan.bindings
                if fact.owner is not None and fact.kind in {"assignment", "declaration"}
            }
            for indexed in file.declarations:
                key = _key(indexed)
                own = scopes.get(_scope(key))
                parent_scope = own.parent_id if own else target_scopes.get(key)
                parent = self.owners.get((file.file, parent_scope))
                if parent is None:
                    continue
                self.parents[indexed.symbol_id] = parent
                self.emit(parent, indexed.symbol_id, "contains")
                if indexed.declaration.kind == "method":
                    self.methods[parent, indexed.declaration.name].append(indexed.symbol_id)

    def imports_and_uses(self):
        """Use only successful unique bindings; evaluation scope is never inferred from names."""
        for file in self.context.files:
            for binding in file.scan.bindings:
                if binding.kind not in {"import_module", "import_symbol"}:
                    continue
                result = self.bindings.resolve_import(file.file, binding)
                if result.status != "resolved":
                    self.counts[result.status] += 1
                    continue
                for target in (*result.symbol_ids, *result.module_file_ids):
                    self.broad(
                        file.symbol_id,
                        target,
                        "imports",
                        (binding.span.line, binding.span.column),
                        1.0,
                        f"python_{result.provenance or 'import'}",
                    )
            for use in file.scan.uses:
                source = self.identities.get((file.file, use.owner), file.symbol_id)
                result = (
                    self.bindings.resolve_base(file.file, use)
                    if use.kind == "base"
                    else self.bindings.resolve_use(file.file, use)
                )
                if result.status != "resolved":
                    self.counts[result.status] += 1
                    continue
                confidence = 0.9 if result.provenance == "self_member" else 1.0
                provenance = f"python_{result.provenance or 'lexical'}"
                site = use.span.line, use.span.column
                for target in (*result.symbol_ids, *result.module_file_ids):
                    if use.kind == "base":
                        if self.emit(source, target, "extends", site, confidence, provenance):
                            self.bases[source].append(target)
                    elif use.kind == "calls":
                        indexed = self.declarations.get(target)
                        if indexed is not None and indexed.declaration.kind in _CALLABLES:
                            self.broad(source, target, "calls", site, confidence, provenance)
                        else:
                            # A known variable/module is a reference, not proof of callability.
                            self.counts["unresolved"] += 1
                            self.emit(source, target, "references", site, confidence, provenance)
                    elif use.kind == "references":
                        self.emit(source, target, "references", site, confidence, provenance)

    def overrides(self):
        """Only a unique method in a unique direct base proves the first-version override."""
        by_owner = defaultdict(dict)
        for (owner, name), methods in self.methods.items():
            by_owner[owner][name] = methods
        for class_id, bases in self.bases.items():
            declaration = self.declarations[class_id].declaration
            if len(declaration.supertypes) != 1 or len(set(bases)) != 1:
                continue
            base = bases[0]
            for name, methods in by_owner.get(class_id, {}).items():
                if len(methods) != 1:
                    continue
                targets = self.methods.get((base, name), ())
                if len(targets) == 1:
                    self.emit(
                        methods[0],
                        targets[0],
                        "overrides",
                        confidence=0.9,
                        provenance="python_direct_override",
                    )


def derive_python_graph(context: RelationContext) -> RelationBatch:
    """Return language-resolved facts; generic indexing validates and deduplicates them."""
    graph = _PythonGraph(context)
    graph.containment()
    graph.imports_and_uses()
    graph.overrides()
    return RelationBatch(tuple(graph.facts), RelationDiagnostics(**graph.counts))
