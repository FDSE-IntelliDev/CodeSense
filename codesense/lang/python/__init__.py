"""Python adapter with lazy tree-sitter initialization."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from codesense.lang.base import Declaration, RelationBatch, RelationContext, ScanResult
from codesense.lang.paths import accepts_python_path
from codesense.lang.python.decorators import finalize_decorators, python_annotation_terms
from codesense.lang.python.scanner import PythonDeclarationScanner

__all__ = ["PythonLanguage"]


class PythonLanguage:
    """Index Python declarations and decorators without executing the source."""

    name = "python"
    file_globs = ("*.py",)
    skip_parts: tuple[str, ...] = ()
    indexed_kinds = frozenset({"class", "function", "method", "field", "variable"})
    container_kinds = frozenset({"class", "function", "method"})
    # Published parser/resolver capability, independent of which edges happen
    # to occur in one particular project snapshot.
    relation_kinds = frozenset(
        {
            "calls",
            "contains",
            "references",
            "imports",
            "in_file",
            "extends",
            "overrides",
        }
    )

    def __init__(self, scanner: PythonDeclarationScanner | None = None) -> None:
        """Use an injected scanner or initialize the grammar on first scan."""
        self._scanner = scanner

    @property
    def scanner(self) -> PythonDeclarationScanner:
        """Return the scanner, loading the grammar only when needed."""
        if self._scanner is None:
            self._scanner = PythonDeclarationScanner.for_python()
        return self._scanner

    def scan(self, source: str) -> ScanResult:
        """Scan source with the same decorator normalization as path-aware scans."""
        return self.scan_file(source, path="")

    def scan_file(self, source: str, *, path: str) -> ScanResult:
        """Finalize decorator facts before indexing this file's postings."""
        return finalize_decorators(self.scanner.scan(source, path=path))

    def annotation_terms(
        self, declaration: Declaration, split: Callable[[str], Sequence[str]]
    ) -> list[tuple[str, str]]:
        """Return the searchable terms supplied by this declaration's decorators."""
        return [
            term for use in declaration.annotations for term in python_annotation_terms(use, split)
        ]

    def accepts_path(self, path: str) -> bool:
        """Filter tests and non-project Python source from corpus discovery."""
        return accepts_python_path(path)

    @property
    def source_rules(self):
        """Publish overridable index scope without changing legacy classifiers."""
        from codesense.lang.paths import python_source_rules

        return python_source_rules()

    def expansions(self) -> Mapping[str, Sequence[tuple[str, float, str]]]:
        """Python supplies no default framework expansions."""
        return {}

    def parser_version(self) -> str:
        """Identify semantics and installed grammar dependencies without loading a parser."""
        from importlib.metadata import PackageNotFoundError, version

        identities = ["python-adapter:1"]
        for distribution in ("tree-sitter", "tree-sitter-languages"):
            try:
                installed = version(distribution)
            except PackageNotFoundError:
                installed = "unavailable"
            identities.append(f"{distribution}:{installed}")
        return ";".join(identities)

    def derive_relations(self, context: RelationContext) -> RelationBatch:
        """Return no generic relations for the Python adapter."""
        return RelationBatch()

    def derive_graph(self, context: RelationContext) -> RelationBatch:
        """Own Python graph resolution, bypassing generic same-name fallbacks."""
        from codesense.lang.python.relations import derive_python_graph

        return derive_python_graph(context)
