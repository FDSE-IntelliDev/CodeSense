"""Normalize file-local Python decorator identities and produce postings."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import replace

from codesense.lang.base import AnnotationUse, Declaration, DeclarationKey, ScanResult
from codesense.lang.python.scopes import PythonScopes

__all__ = ["finalize_decorators", "python_annotation_terms"]

_BUILTINS = {"staticmethod", "classmethod", "property"}
_MODIFIERS = {
    "builtins.staticmethod": "staticmethod",
    "builtins.classmethod": "classmethod",
    "builtins.property": "property",
    "abc.abstractmethod": "abstractmethod",
}
_ARG_TOKEN = re.compile(r"\w+")


def python_annotation_terms(
    use: AnnotationUse, split: Callable[[str], Sequence[str]]
) -> list[tuple[str, str]]:
    """Index raw and confirmed names along with Unicode argument fragments."""
    terms = [(use.at_name, "annotation")]
    terms.extend((token, "annotation") for token in split(use.name))
    if use.canonical_name:
        terms.append((f"@{use.canonical_name}", "annotation"))
        terms.extend((token, "annotation") for token in split(use.canonical_name))
    terms.extend(
        (token.lower(), "annotation_arg")
        for token in _ARG_TOKEN.findall(use.args)
        if not token.isdigit()
    )
    return list(dict.fromkeys(terms))


def finalize_decorators(scan: ScanResult) -> ScanResult:
    """Finalize annotations and modifiers before the adapter returns Stage 1 facts."""
    if not any(declaration.annotations for declaration in scan.declarations):
        return scan
    scopes = PythonScopes(
        scan.scopes, scan.bindings, scan.declarations, diagnostics=scan.diagnostics.items
    )
    return replace(
        scan,
        declarations=tuple(
            _resolve_decorators(declaration, scopes) for declaration in scan.declarations
        ),
    )


def _resolve_decorators(declaration: Declaration, scopes: PythonScopes) -> Declaration:
    """Evaluate decorator names in the environment that owns the declaration."""
    definition = declaration.definition_span
    if not declaration.annotations or definition is None:
        return declaration
    key = DeclarationKey(declaration.qualified_name, definition.line, definition.column)
    environment = scopes.definition_environment(key)
    if environment is None:
        return declaration

    annotations = []
    modifiers = set(declaration.modifiers)
    for use in declaration.annotations:
        canonical = _canonical_name(use, scopes, environment)
        annotations.append(replace(use, canonical_name=canonical))
        if canonical in _MODIFIERS:
            modifiers.add(_MODIFIERS[canonical])
    return replace(declaration, annotations=tuple(annotations), modifiers=frozenset(modifiers))


def _canonical_name(use: AnnotationUse, scopes: PythonScopes, environment: str) -> str:
    """Confirm only explicit absolute imports and unshadowed builtin identities."""
    parts = tuple(part.strip() for part in use.name.split("."))
    if not all(part.isidentifier() for part in parts):
        return ""
    root = parts[0]
    result = scopes.lookup(root, scope_id=environment, line=use.line, allow_forward=False)
    if result.status == "missing" and len(parts) == 1 and root in _BUILTINS:
        return f"builtins.{root}"
    fact = result.binding
    if (
        fact is None
        or fact.kind not in {"import_module", "import_symbol"}
        or fact.relative_level
        or not fact.target
    ):
        return ""
    return ".".join((fact.target, *parts[1:]))
