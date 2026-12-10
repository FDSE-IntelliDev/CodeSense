"""What a language must provide, and the vocabulary every language speaks.

Adding a language means writing one `Language` adapter -- everything above
this layer (postings, graph construction, grounding, search) is written
against these scan facts and never against Java.

The types here are the negotiated middle ground. They are deliberately not
"the union of every language's AST": that would make the adapter trivial and
every consumer complicated. They are instead **what retrieval needs**:

    what is it        kind, name, container
    what does it say  signature, doc, annotations, modifiers
    what does it use  calls, local_types, supertypes

A language that has no annotations leaves the tuple empty; one whose
"modifiers" are decorators maps them onto `modifiers`. The mapping is the
adapter's job and its judgement call, which is exactly where it belongs.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

__all__ = [
    "AnnotationUse",
    "BindingFact",
    "Declaration",
    "DeclarationKey",
    "FileScanner",
    "IndexedDeclaration",
    "IndexedSource",
    "Invocation",
    "Language",
    "ParserUnavailableError",
    "ProjectGraphDeriver",
    "ReferenceUse",
    "RelationBatch",
    "RelationContext",
    "RelationDiagnostics",
    "RelationFact",
    "ScanDiagnostic",
    "ScanDiagnostics",
    "ScanResult",
    "ScopeFact",
    "SourceSpan",
    "UseFact",
]


class ParserUnavailableError(RuntimeError):
    """A parser dependency or grammar is unavailable for a language."""

    def __init__(self, language: str, detail: str) -> None:
        """Retain the affected language and the parser setup failure."""
        self.language = language
        self.detail = detail
        super().__init__(f"{language} parser unavailable: {detail}")


@dataclass(frozen=True, slots=True)
class SourceSpan:
    """A source range with an inclusive start and exclusive end.

    Both endpoint lines are one-based. Both columns are zero-based UTF-8
    byte offsets within their respective lines.
    """

    line: int
    column: int
    end_line: int
    end_column: int


@dataclass(frozen=True, slots=True)
class DeclarationKey:
    """A lexical name and definition position identify a declaration in one file.

    The definition line is one-based and the column is a zero-based UTF-8
    byte offset within that line. Pair this key with ``IndexedDeclaration.file``
    for project-wide identity.
    """

    lexical_name: str
    definition_line: int
    definition_column: int


@dataclass(frozen=True, slots=True)
class ScanDiagnostic:
    """A source diagnostic with code ``error``, ``missing``, or ``skipped_declaration``."""

    code: str
    span: SourceSpan
    message: str = ""


@dataclass(frozen=True, slots=True)
class ScanDiagnostics:
    """Source diagnostics and the counts of recovered and skipped declarations."""

    items: tuple[ScanDiagnostic, ...] = ()
    recovered_declarations: int = 0
    skipped_declarations: int = 0


@dataclass(frozen=True, slots=True)
class ScopeFact:
    """One lexical scope of kind ``module``, ``class``, ``function``, or ``lambda``.

    The lexical owner and definition position identify a scope within a file.
    The root scope has ID ``module`` and parent ``None``. Other parent IDs
    describe lexical containment. Name lookup follows language-specific rules.
    ``deferred=None`` uses the normal kind semantics. Synthetic eager comprehension
    scopes set False; generator bodies set True. Both retain function-local names.
    """

    scope_id: str
    parent_id: str | None
    kind: str
    span: SourceSpan
    deferred: bool | None = None


@dataclass(frozen=True, slots=True)
class BindingFact:
    """A name binding in a file-local scope.

    Kinds are ``declaration``, ``parameter``, ``assignment``, ``deletion``,
    ``import_module``, ``import_symbol``, ``global``, and ``nonlocal``.
    An empty ``target`` preserves a binding whose destination is unknown.
    ``owner`` identifies the associated
    declaration when present. ``relative_level`` records relative import depth.
    ``conditional`` marks a binding in a potentially bypassed branch of its
    scope. ``imported_module`` is the module loaded by the import statement,
    which can differ from the value named by ``target``. Python parameter
    bindings use ``parameter_kind`` to distinguish ``positional``, ``vararg``,
    ``keyword_only``, and ``kwarg`` slots.
    """

    scope_id: str
    name: str
    kind: str
    target: str
    span: SourceSpan
    owner: DeclarationKey | None = None
    relative_level: int = 0
    conditional: bool = False
    imported_module: str = ""
    parameter_kind: str = ""


@dataclass(frozen=True, slots=True)
class UseFact:
    """A syntactic use with a relation name or ``base`` as its kind.

    The scope is the expression's evaluation environment. Decorators, default
    values and bases use the enclosing scope, while a function body uses its
    own scope. The qualifier distinguishes member access from bare name lookup.
    The owner identifies the associated declaration when present.
    """

    scope_id: str
    kind: str
    name: str
    span: SourceSpan
    owner: DeclarationKey | None = None
    qualifier: str = ""
    target_kind: str = ""


@dataclass(frozen=True, slots=True)
class Invocation:
    """One call site.

    ``receiver`` is the raw text left of the dot (`""` means no receiver, so
    `m()` or `this.m()`). The text is kept rather than resolved here:
    resolving needs the whole project's type table, which belongs to
    `codesense.indexing.graph`.
    """

    name: str
    receiver: str = ""
    line: int = 0


@dataclass(frozen=True, slots=True)
class AnnotationUse:
    """One use of an annotation, decorator, or attribute.

    Java annotations, Python decorators, C# attributes and Rust derives all
    land here. ``target_kind`` records what it is attached to -- the same
    annotation on a method and on a class usually mean different things.
    ``canonical_name`` is the identity confirmed during scanning and is empty
    when the adapter leaves the source spelling unresolved.
    """

    name: str
    args: str = ""
    target_kind: str = ""
    target_name: str = ""
    line: int = 0
    canonical_name: str = ""

    @property
    def at_name(self) -> str:
        """The ``@``-prefixed spelling, used as the expansion table's key."""
        return f"@{self.name}"


@dataclass(frozen=True, slots=True)
class Declaration:
    """One indexable declaration, in language-neutral terms.

    The display range may include decorations. ``definition_span`` starts at
    the definition itself when available. ``parse_status`` is ``complete`` or
    ``recovered`` for a declaration retained through source error recovery.
    """

    name: str
    kind: str
    line: int = 0
    end_line: int = 0
    container: str = ""
    signature: str = ""
    doc: str = ""
    modifiers: frozenset[str] = frozenset()
    annotations: tuple[AnnotationUse, ...] = ()

    #: Call sites within this declaration's body, carrying the **receiver
    #: expression** so downstream can narrow by type without a type checker.
    calls: tuple[Invocation, ...] = ()

    #: `variable name -> declared type` visible inside this declaration.
    #: Empty for languages without declared types; call resolution then falls
    #: back to matching on name, which the confidence score reflects.
    local_types: tuple[tuple[str, str], ...] = ()

    #: What this type extends or implements. Method lookup walks up it.
    supertypes: tuple[str, ...] = ()

    #: Zero-based columns complete the existing one-based line range. Keeping
    #: these after the original fields preserves positional construction.
    column: int = 0
    end_column: int = 0

    #: Project-language identity used for exact reference resolution. This is
    #: separate from ``container``, whose value remains purely structural.
    qualified_name: str = ""

    #: Normalized callable parameter types used by language relation resolvers.
    parameter_types: tuple[str, ...] = ()

    definition_span: SourceSpan | None = None
    parse_status: str = "complete"

    #: Direct body identifiers and string/bytes literals for low-weight body indexing.
    body_identifiers: tuple[str, ...] = ()
    body_literals: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class IndexedDeclaration:
    """A declaration paired with its stable project symbol identifier."""

    symbol_id: int
    file: str
    declaration: Declaration


@dataclass(frozen=True, slots=True)
class IndexedSource:
    """Scanned file facts paired with the file node and declaration IDs.

    ``file`` is the repository-relative POSIX path. ``symbol_id`` is the ID
    assigned to the file node, including for files with no declarations.
    """

    file: str
    symbol_id: int
    scan: ScanResult
    declarations: tuple[IndexedDeclaration, ...]


@dataclass(frozen=True, slots=True)
class RelationContext:
    """Read-only project declarations and optional file facts for one adapter."""

    declarations: tuple[IndexedDeclaration, ...]
    files: tuple[IndexedSource, ...] = ()


@dataclass(frozen=True, slots=True)
class RelationFact:
    """One language-resolved relation ready for generic index validation."""

    source_id: int
    target_id: int
    kind: str
    site: tuple[int, int] | None = None
    confidence: float = 1.0
    provenance: str = ""


@dataclass(frozen=True, slots=True)
class RelationDiagnostics:
    """Aggregate reasons why an adapter declined to emit relation facts."""

    unresolved: int = 0
    ambiguous: int = 0
    skipped: int = 0


@dataclass(frozen=True, slots=True)
class RelationBatch:
    """Relation facts and diagnostics produced by one language adapter."""

    facts: tuple[RelationFact, ...] = ()
    diagnostics: RelationDiagnostics = field(default_factory=RelationDiagnostics)


@dataclass(frozen=True, slots=True)
class ReferenceUse:
    """One syntactic use of a potentially indexable target.

    The language adapter records source facts only. Resolving ``name`` or
    ``qualified_name`` against project declarations belongs to the indexing
    graph, after every file has been scanned.
    """

    name: str
    line: int
    column: int = 0
    relation: str = "references"
    target_kind: str = ""
    qualified_name: str = ""


@dataclass(frozen=True, slots=True)
class ScanResult:
    """Declarations, references, lexical facts and diagnostics from one parse."""

    declarations: tuple[Declaration, ...]
    references: tuple[ReferenceUse, ...] = ()
    scopes: tuple[ScopeFact, ...] = ()
    bindings: tuple[BindingFact, ...] = ()
    uses: tuple[UseFact, ...] = ()
    diagnostics: ScanDiagnostics = field(default_factory=ScanDiagnostics)


@runtime_checkable
class FileScanner(Protocol):
    """Optional support for scanning with a repository-relative POSIX path."""

    def scan_file(self, source: str, *, path: str) -> ScanResult:
        """Produce scan facts using the source file's repository path."""
        ...


@runtime_checkable
class ProjectGraphDeriver(Protocol):
    """Optional support for deriving adapter-owned project graph relations."""

    def derive_graph(self, context: RelationContext) -> RelationBatch:
        """Derive language graph relations once file and declaration IDs exist."""
        ...


@runtime_checkable
class Language(Protocol):
    """The adapter one language needs to supply.

    Everything is a property rather than a constant so an adapter can compute
    it -- a language whose file extensions depend on a dialect is free to.
    """

    #: Stable identifier, stored on every symbol. Queries filter on it.
    name: str

    #: Globs for source files, e.g. ``("*.java",)``.
    file_globs: tuple[str, ...]

    #: Path fragments whose files are skipped: tests, generated code, vendored
    #: dependencies. These dilute ICF and are almost never a query's target.
    skip_parts: tuple[str, ...]

    #: Kinds worth indexing. Parameters and locals are usually excluded -- they
    #: are enormously numerous and rarely queried on their own.
    indexed_kinds: frozenset[str]

    #: Kinds that can contain other declarations, so `contains` edges can be
    #: derived from the container field.
    container_kinds: frozenset[str]

    def scan(self, source: str) -> ScanResult:
        """Parse one file into declarations and syntactic reference uses.

        Must not raise on malformed input if it can avoid it: one unparseable
        file should cost that file, not the build. Adapters should derive both
        result collections from the same parse tree.
        """
        ...

    def expansions(self) -> Mapping[str, Sequence[tuple[str, float, str]]]:
        """Relations the language or its frameworks declare as fact.

        Spring's `@RestController` really *is* `@Controller` plus
        `@ResponseBody`, and that is not an estimate -- it is written in the
        framework's source. Such entries enter the expansion table at 1.0,
        above anything a vector or a lexical rule can claim.

        Return an empty mapping when the language has nothing of the sort.
        """
        ...

    def derive_relations(self, context: RelationContext) -> RelationBatch:
        """Resolve language-specific project relations after symbol IDs exist."""
        ...


@dataclass
class LanguageRegistry:
    """Languages by name.

    A registry rather than a dict so a duplicate registration fails loudly.
    Two adapters silently claiming `java` would make which one runs depend on
    import order.
    """

    _by_name: dict[str, Language] = field(default_factory=dict)

    def register(self, language: Language) -> Language:
        if language.name in self._by_name:
            raise ValueError(f"a language named {language.name!r} is already registered")
        self._by_name[language.name] = language
        return language

    def get(self, name: str) -> Language:
        try:
            return self._by_name[name]
        except KeyError:
            known = ", ".join(sorted(self._by_name)) or "none"
            raise KeyError(f"unknown language {name!r}; registered: {known}") from None

    def for_path(self, path: str) -> Language | None:
        """The language claiming this file, or None.

        Used to index a repository that holds more than one language.
        """
        from fnmatch import fnmatch

        for language in self._by_name.values():
            if any(fnmatch(path, glob) for glob in language.file_globs):
                return language
        return None

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._by_name))

    def __len__(self) -> int:
        return len(self._by_name)
