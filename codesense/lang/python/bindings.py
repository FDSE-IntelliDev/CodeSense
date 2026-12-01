"""Static project binding resolution over Python scanner facts."""

from __future__ import annotations

import keyword
import re
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Literal

from codesense.lang.base import (
    BindingFact,
    DeclarationKey,
    IndexedDeclaration,
    IndexedSource,
    RelationContext,
    UseFact,
)
from codesense.lang.python.scopes import PythonScopes

__all__ = ["BindingResolution", "PythonBindings"]

_IMPORT_KINDS = {"import_module", "import_symbol"}
_DEFINITION_KINDS = {"declaration", "assignment"}
_QUALIFIER_TOKENS = re.compile(r"[().]|[^().\s]+")
_PackageTree = dict[str, "_PackageTree"]
_Position = tuple[int, int]
_PrefixLoads = dict[tuple[str, ...], list[tuple[_Position, str]]]


@dataclass(frozen=True, slots=True)
class BindingResolution:
    """The project IDs supported by a use or import, in deterministic order."""

    symbol_ids: tuple[int, ...] = ()
    module_file_ids: tuple[int, ...] = ()
    status: Literal["resolved", "ambiguous", "unresolved"] = "unresolved"
    provenance: str = ""


def _resolution(
    symbols: Iterable[int] = (),
    modules: Iterable[int] = (),
    provenance: str = "",
) -> BindingResolution:
    """Collapse equivalent paths to the same declaration or file."""
    symbol_ids = tuple(sorted(set(symbols)))
    module_ids = tuple(sorted(set(modules)))
    count = len(symbol_ids) + len(module_ids)
    if count > 1:
        return BindingResolution(symbol_ids, module_ids, "ambiguous", provenance)
    if count:
        return BindingResolution(symbol_ids, module_ids, "resolved", provenance)
    return BindingResolution()


def _merge(
    alternatives: Iterable[BindingResolution], *, uncertain: bool = False
) -> BindingResolution:
    """Merge known targets without turning uncertainty into a unique edge."""
    symbols = set()
    modules = set()
    provenances = set()
    for alternative in alternatives:
        symbols.update(alternative.symbol_ids)
        modules.update(alternative.module_file_ids)
        if alternative.provenance:
            provenances.add(alternative.provenance)
        uncertain = uncertain or alternative.status == "ambiguous"
    provenance = (
        "package_boundary" if "package_boundary" in provenances else min(provenances, default="")
    )
    result = _resolution(symbols, modules, provenance)
    if uncertain and (result.status != "unresolved" or provenances):
        return replace(result, status="ambiguous", provenance=provenance)
    return result


def _binding_end(fact: BindingFact) -> _Position:
    """Use the same import and wildcard completion positions as lexical lookup."""
    return fact.span.end_line, fact.span.end_column


def _scope_id(key: DeclarationKey) -> str:
    """Rebuild the scanner's scope identity from a declaration definition."""
    return f"{key.lexical_name}@{key.definition_line}:{key.definition_column}"


def _static_path(expression: str) -> tuple[str, ...]:
    """Accept identifiers, dots and parentheses wrapping a complete receiver."""
    names = []
    needs_name = True
    parentheses = 0
    for token in _QUALIFIER_TOKENS.findall(expression):
        if needs_name and token == "(" and not names:
            parentheses += 1
        elif needs_name and token.isidentifier() and not keyword.iskeyword(token):
            names.append(token)
            needs_name = False
        elif not needs_name and token == ")" and parentheses:
            parentheses -= 1
        elif not needs_name and token == ".":
            needs_name = True
        else:
            return ()
    return tuple(names) if not needs_name and not parentheses else ()


class PythonBindings:
    """Index static module names and declaration identities for a project."""

    def __init__(self, context: RelationContext) -> None:
        """Build module/package candidates and per-file lexical lookup tables."""
        self._files = {source.symbol_id: source for source in context.files}
        self._symbols: dict[int, IndexedDeclaration] = {}
        self._symbol_keys: dict[tuple[str, DeclarationKey], int] = {}
        self._symbol_scopes: dict[int, str] = {}
        self._scopes: dict[str, PythonScopes] = {}
        self._module_ends: dict[str, _Position] = {}
        self._exports: dict[tuple[str, str, str], list[int]] = defaultdict(list)
        self._uncertain_exports: set[tuple[str, str, str]] = set()
        self._receivers: dict[tuple[str, str], BindingFact] = {}
        self._method_classes: dict[tuple[str, str], int] = {}
        self._module_names: dict[str, tuple[tuple[str, str], ...]] = {}
        self._modules: dict[tuple[str | None, str], set[int]] = defaultdict(set)
        self._package_loads: dict[tuple[str, BindingFact], _PrefixLoads] = {}

        paths = {source.file: PurePosixPath(source.file) for source in context.files}
        init_parents: _PackageTree = {}
        for path in paths.values():
            if path.name == "__init__.py":
                directory = init_parents
                for part in path.parts[:-1]:
                    directory = directory.setdefault(part, {})
                directory[""] = {}  # A package marker, even if the initializer has no declarations.
        for source in context.files:
            self._index_modules(source, paths[source.file], init_parents)
            self._index_scope(source)
            self._index_package_loads(source)

    def _index_modules(
        self, source: IndexedSource, path: PurePosixPath, init_parents: _PackageTree
    ) -> None:
        """Choose the outermost regular package boundary across all ancestors."""
        if path.suffix != ".py":
            return
        directories = path.parts[:-1]
        root_depths = [0]
        directory = init_parents
        for depth, part in enumerate(directories):
            if "" in directory or part not in directory:
                break
            directory = directory[part]
            if "" in directory:
                if depth:
                    root_depths.append(depth)
                break
        identities = []
        for depth in root_depths:
            pieces = directories[depth:]
            if path.name != "__init__.py":
                pieces += (path.stem,)
            if not pieces or not all(part.isidentifier() for part in pieces):
                continue
            module = ".".join(pieces)
            root_name = "/".join(directories[:depth]) or "."
            identities.append((root_name, module))
            self._modules[root_name, module].add(source.symbol_id)
            self._modules[None, module].add(source.symbol_id)
        self._module_names[source.file] = tuple(identities)

    def _index_scope(self, source: IndexedSource) -> None:
        """Link definition positions to indexed symbols and exact class scopes."""
        scan = source.scan
        file = source.file
        self._scopes[file] = PythonScopes(
            scan.scopes, scan.bindings, scan.declarations, diagnostics=scan.diagnostics.items
        )
        scopes = {scope.scope_id: scope for scope in scan.scopes}
        module = scopes.get("module")
        if module is not None:
            self._module_ends[file] = module.span.end_line, module.span.end_column
        class_ids = {}
        receiver_methods = set()
        for indexed in source.declarations:
            decl = indexed.declaration
            span = decl.definition_span
            key = DeclarationKey(
                decl.qualified_name or decl.name,
                span.line if span is not None else decl.line,
                span.column if span is not None else decl.column,
            )
            symbol_id = indexed.symbol_id
            self._symbols[symbol_id] = indexed
            self._symbol_keys[file, key] = symbol_id
            if decl.kind == "class":
                scope_id = _scope_id(key)
                class_ids[scope_id] = symbol_id
                self._symbol_scopes[symbol_id] = scope_id
            elif decl.kind == "method" and "staticmethod" not in decl.modifiers:
                receiver_methods.add(_scope_id(key))

        # Keep all direct module/class declarations, including repeated property definitions.
        for fact in scan.bindings:
            scope = scopes.get(fact.scope_id)
            if scope is None:
                continue
            if scope.kind in {"module", "class"}:
                export = file, fact.scope_id, fact.name
                symbol_id = self._symbol_keys.get((file, fact.owner))
                if fact.kind in _DEFINITION_KINDS and fact.target and symbol_id is not None:
                    self._exports[export].append(symbol_id)
                    if fact.conditional:
                        self._uncertain_exports.add(export)
                else:
                    self._uncertain_exports.add(export)
            if (
                fact.kind == "parameter"
                and scope.scope_id in receiver_methods
                and scope.parent_id in class_ids
            ):
                method = file, scope.scope_id
                current = self._receivers.get(method)
                if current is None or (fact.span.line, fact.span.column) < (
                    current.span.line,
                    current.span.column,
                ):
                    self._receivers[method] = fact
                    self._method_classes[method] = class_ids[scope.parent_id]

    def _index_package_loads(self, source: IndexedSource) -> None:
        """Index loaded prefixes within each uninterrupted same-package binding run."""
        by_name: dict[tuple[str, str], list[BindingFact]] = defaultdict(list)
        wildcards: dict[str, list[_Position]] = defaultdict(list)
        for fact in source.scan.bindings:
            if fact.name == "*":
                wildcards[fact.scope_id].append(_binding_end(fact))
            else:
                by_name[fact.scope_id, fact.name].append(fact)
        for positions in wildcards.values():
            positions.sort()
        for (scope_id, _), facts in by_name.items():
            if len(facts) < 2:
                continue
            facts.sort(key=_binding_end)
            history: _PrefixLoads = defaultdict(list)
            previous_star = 0
            for fact in facts:
                position = _binding_end(fact)
                star_count = bisect_right(wildcards.get(scope_id, ()), position)
                if star_count != previous_star:
                    history = defaultdict(list)
                    previous_star = star_count
                if (
                    fact.kind != "import_module"
                    or fact.conditional
                    or fact.target != fact.name
                    or not fact.imported_module.startswith(f"{fact.target}.")
                ):
                    history = defaultdict(list)
                    continue
                self._package_loads[source.file, fact] = history
                parts = tuple(fact.imported_module.split(".")[1:])
                for length in range(1, len(parts) + 1):
                    history[parts[:length]].append((position, fact.imported_module))

    def _import_modules(
        self, file: str, module: str, level: int
    ) -> tuple[tuple[str | None, str], ...]:
        """Expand an import under each supported package interpretation of its file."""
        if level == 0:
            return ((None, module),)
        source_is_package = PurePosixPath(file).name == "__init__.py"
        candidates = []
        for root, identity in self._module_names.get(file, ()):
            parts = identity.split(".")
            package_length = len(parts) - (not source_is_package) - level + 1
            if package_length > 0:
                prefix = ".".join(parts[:package_length])
                candidates.append((root, f"{prefix}.{module}" if module else prefix))
        return tuple(candidates)

    def _module_provenance(self, module: str, files: Iterable[int]) -> str:
        """Distinguish inferred package roots from the repository-root view."""
        for file_id in files:
            if (".", module) not in self._module_names[self._files[file_id].file]:
                return "package_boundary"
        return "repository_root"

    def _export(self, file: str, scope_id: str, name: str) -> BindingResolution | None:
        """Return None only when the attribute is absent from known scope facts."""
        if scope_id == "module":
            line, column = self._module_ends.get(file, (0, 0))
            lookup = self._scopes[file].lookup(name, scope_id=scope_id, line=line, column=column)
            if lookup.status == "missing":
                return None
            fact = lookup.binding
            if lookup.status != "found" or fact is None or not fact.target:
                return BindingResolution()
            if fact.kind not in _DEFINITION_KINDS:
                return BindingResolution()
            if fact.scope_id != scope_id:
                # Eager class-suite directives update this namespace, not the raw export pool.
                symbol = self._symbol_keys.get((file, fact.owner))
                return _resolution((symbol,)) if symbol is not None else BindingResolution()
        key = file, scope_id, name
        candidates = self._exports.get(key, ())
        if len(candidates) > 1:
            return _resolution(candidates)
        if key in self._uncertain_exports or (file, scope_id, "*") in self._uncertain_exports:
            return BindingResolution()
        return _resolution(candidates) if candidates else None

    def _resolve_from_import(self, file: str, binding: BindingFact) -> BindingResolution:
        """Resolve a named from-import as a direct export or a child module."""
        module, _, name = binding.target.rpartition(".")
        candidates = self._import_modules(
            file, binding.imported_module or module, binding.relative_level
        )
        options = []
        unknown_attribute = False
        for root, package in candidates:
            child = f"{package}.{name}" if package else name
            parents = self._modules.get((root, package), ())
            children = self._modules.get((root, child), ())
            by_root: dict[str, list[int]] = defaultdict(list)
            child_roots: dict[str, set[int]] = defaultdict(set)
            for parent_id in parents:
                for candidate_root, identity in self._module_names[self._files[parent_id].file]:
                    if identity == package and (root is None or candidate_root == root):
                        by_root[candidate_root].append(parent_id)
            for child_id in children:
                for candidate_root, identity in self._module_names[self._files[child_id].file]:
                    if identity == child and (root is None or candidate_root == root):
                        child_roots[candidate_root].add(child_id)

            # A present package attribute takes precedence over a child file
            # in the same interpretation. Namespace paths can lack a file node.
            for candidate_root in by_root.keys() | child_roots.keys():
                provenance = "repository_root" if candidate_root == "." else "package_boundary"
                files = by_root.get(candidate_root, ())
                fallback = child_roots.get(candidate_root, ())
                if not files:
                    options.append(_resolution(modules=fallback, provenance=provenance))
                for parent_id in files:
                    path = self._files[parent_id].file
                    exported = self._export(path, "module", name)
                    if exported is None and PurePosixPath(path).name == "__init__.py":
                        options.append(_resolution(modules=fallback, provenance=provenance))
                        unknown_attribute = unknown_attribute or not fallback
                    elif exported is not None:
                        unknown_attribute = unknown_attribute or exported.status == "unresolved"
                        if exported.status != "unresolved":
                            options.append(replace(exported, provenance=provenance))
                    else:
                        # An admissible module with no export still constrains the decision.
                        unknown_attribute = True
        return _merge(options, uncertain=unknown_attribute)

    def resolve_import(self, file: str, binding: BindingFact) -> BindingResolution:
        """Resolve the imported object, even if its binding uses a shorter name."""
        if binding.kind not in _IMPORT_KINDS or binding.name == "*" or not binding.target:
            return BindingResolution()
        if binding.kind == "import_symbol":
            return self._resolve_from_import(file, binding)

        module = binding.imported_module or binding.target
        matches = self._modules.get((None, module), ())
        return _resolution(modules=matches, provenance=self._module_provenance(module, matches))

    def _self_class(self, file: str, binding: BindingFact) -> BindingResolution:
        """Use a conventional first method parameter with a proven lexical owner."""
        method = file, binding.scope_id
        if (
            binding.name not in {"self", "cls"}
            or binding.parameter_kind != "positional"
            or self._receivers.get(method) != binding
        ):
            return BindingResolution()
        return _resolution((self._method_classes[method],), provenance="self_member")

    def _resolve_binding(
        self, file: str, binding: BindingFact, path: tuple[str, ...]
    ) -> tuple[BindingResolution, tuple[str, ...]]:
        """Resolve the root binding and return the remaining member path."""
        if binding.kind == "import_module":
            # An unaliased import loads pkg.sub but binds pkg in local scope.
            # Consume the explicitly loaded suffix only when present at the use.
            actual = binding.imported_module or binding.target
            if actual == binding.target:
                return self.resolve_import(file, binding), path
            parts = actual.split(".")
            consumed = 0
            for name, loaded in zip(path, parts[1:], strict=False):
                if name != loaded:
                    break
                consumed += 1
            if consumed == len(parts) - 1:
                return self.resolve_import(file, binding), path[consumed:]
            prior_load = None
            history = self._package_loads.get((file, binding), {})
            for length in range(len(path), consumed, -1):
                loads = history.get(path[:length], ())
                index = bisect_right(loads, _binding_end(binding), key=lambda load: load[0]) - 1
                if index >= 0:
                    consumed = length
                    prior_load = loads[index][1]
                    break
            prefix = ".".join(parts[: consumed + 1])
            if prior_load is not None:
                prefix = ".".join((binding.target, *path[:consumed]))
            roots = {
                root
                for file_id in self._modules.get((None, actual), ())
                for root, identity in self._module_names[self._files[file_id].file]
                if identity == actual
            }
            proven_roots = (
                roots
                if prior_load is None
                else {root for root in roots if (root, prior_load) in self._modules}
            )
            matches = {
                match for root in proven_roots for match in self._modules.get((root, prefix), ())
            }
            result = _resolution(
                modules=matches, provenance=self._module_provenance(prefix, matches)
            )
            if matches and proven_roots != roots:
                result = replace(result, status="ambiguous")
            return (
                result,
                path[consumed:],
            )
        if binding.kind == "import_symbol":
            return self.resolve_import(file, binding), path
        if binding.kind in _DEFINITION_KINDS and binding.target:
            symbol = self._symbol_keys.get((file, binding.owner))
            if symbol is not None:
                return _resolution((symbol,), provenance="lexical"), path
        if path and binding.kind == "parameter":
            return self._self_class(file, binding), path
        return BindingResolution(), path

    def _resolve_members(
        self, file: str, binding: BindingFact, path: tuple[str, ...]
    ) -> BindingResolution:
        """Follow a static member chain across each identifiable receiver candidate."""
        result, remaining = self._resolve_binding(file, binding, path)
        provenance = result.provenance
        for member in remaining:
            options = []
            for file_id in result.module_file_ids:
                target = self._export(self._files[file_id].file, "module", member)
                if target is not None:
                    options.append(target)
            for symbol_id in result.symbol_ids:
                scope_id = self._symbol_scopes.get(symbol_id)
                if scope_id is not None:
                    target = self._export(self._symbols[symbol_id].file, scope_id, member)
                    if target is not None:
                        options.append(target)
            ambiguous = result.status == "ambiguous"
            result = _merge(options, uncertain=ambiguous)
            if ambiguous and result.status == "unresolved":
                return BindingResolution(status="ambiguous", provenance=provenance)
        return result if result.status == "unresolved" else replace(result, provenance=provenance)

    def resolve_use(self, file: str, use: UseFact) -> BindingResolution:
        """Resolve a bare name or statically qualified member at its lexical use."""
        scopes = self._scopes.get(file)
        if scopes is None:
            return BindingResolution()
        qualifier = _static_path(use.qualifier) if use.qualifier else ()
        if use.qualifier and not qualifier:
            return BindingResolution()

        name, *members = (*qualifier, use.name)
        lookup = scopes.lookup(
            name, scope_id=use.scope_id, line=use.span.line, column=use.span.column
        )
        path = tuple(members)
        if lookup.binding is not None and lookup.status == "found":
            return self._resolve_members(file, lookup.binding, path)
        return _merge(
            (self._resolve_members(file, fact, path) for fact in lookup.candidates),
            uncertain=bool(lookup.candidates),
        )

    def resolve_base(self, file: str, use: UseFact) -> BindingResolution:
        """Resolve class bases using the same lexical environment as header uses."""
        result = self.resolve_use(file, use)
        if result.status == "ambiguous":
            return result
        if result.symbol_ids and self._symbols[result.symbol_ids[0]].declaration.kind == "class":
            return result
        return BindingResolution()
