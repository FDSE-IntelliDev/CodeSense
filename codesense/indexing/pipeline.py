"""Scanning a repository into an index.

Orchestration only -- the work is in `postings`, `graph`, and the language
adapter. What this module owns is the **order**, and one ordering decision is
load-bearing:

    scan  ->  lexicon  ->  segment  ->  edges

Compound segmentation cannot happen during the scan, because the lexicon it
needs is built from the whole repository's vocabulary and does not exist until
the scan finishes. Running it afterwards over the postings costs no second
parse: the postings already record which symbols carry `iostat`, so its pieces
inherit exactly those.

One parse also produces the training corpus. Scanning netty takes twenty
seconds, and making the grounding stage re-read every file would double that
for nothing.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from codesense.indexing.graph import GraphBuilder
from codesense.indexing.postings import PostingTable, declaration_terms, path_terms
from codesense.indexing.relations import build_relation_edges, deduplicate_edge_rows
from codesense.lang.base import (
    Declaration,
    FileScanner,
    IndexedDeclaration,
    IndexedSource,
    Language,
    ParserUnavailableError,
    ProjectGraphDeriver,
    ReferenceUse,
    RelationContext,
    ScanResult,
)
from codesense.source.discovery import source_spec
from codesense.source.models import SourceFile, SourcePolicy, SourceProgress
from codesense.source.prepare import prepare_sources
from codesense.text.corpus import corpus_sentences
from codesense.text.split import Splitter, split_identifier

__all__ = ["BuildResult", "Stats", "build_index"]

_log = logging.getLogger(__name__)

#: Most doc characters kept on the symbol itself. This is what `intent` shows
#: the model, and whole javadocs would put token cost out of control.
DOC_KEEP_CHARS = 400

#: Kinds whose bodies hold calls. Named generically so an adapter using
#: `function` rather than `method` needs no change here.
_CALLABLE_KINDS = frozenset({"method", "constructor", "function"})


@dataclass
class Stats:
    """What the build saw. Printed by the CLI and asserted on by tests."""

    files: int = 0
    failed: int = 0
    declarations: int = 0
    symbols: int = 0
    annotations: int = 0
    postings: int = 0
    edges: int = 0
    contains: int = 0
    calls: int = 0
    typed: int = 0
    ambiguous: int = 0
    unresolved: int = 0
    references: int = 0
    imports: int = 0
    reference_ambiguous: int = 0
    reference_unresolved: int = 0
    segmented: int = 0
    languages: tuple[str, ...] = ()
    relation_counts: dict[str, int] = field(default_factory=dict)
    relation_unresolved: int = 0
    relation_ambiguous: int = 0
    relation_skipped: int = 0
    relation_failures: int = 0
    recovered_files: int = 0
    complete_files: int = 0


@dataclass
class BuildResult:
    """The index payload plus the corpus that fell out of the same parse."""

    payload: dict[str, Any]
    sentences: list[list[str]] = field(default_factory=list)
    stats: Stats = field(default_factory=Stats)


@dataclass(frozen=True, slots=True)
class _IndexedFile:
    """A successfully scanned file awaiting its stable Element ID."""

    path: str
    language: str
    lines: int
    declarations: tuple[tuple[Declaration, int], ...]
    references: tuple[ReferenceUse, ...]
    scan: ScanResult


def build_index(
    root: Path,
    *,
    languages: Sequence[Language] | None = None,
    segment: bool = True,
    progress: Callable[[int, int], None] | None = None,
    corpus_observer: Callable[[str, Sequence[Sequence[str]]], None] | None = None,
    source_policy: SourcePolicy | None = None,
    source_progress: SourceProgress | None = None,
    excluded_roots: Sequence[Path] = (),
) -> BuildResult:
    """Scan a repository into an index payload and a training corpus.

    ``languages`` defaults to every registered adapter, so a mixed repository
    indexes in one pass. ``segment`` turns off compound splitting, which is
    what an A/B against an index built without it needs.
    """
    if languages is None:
        from codesense.lang import LANGUAGES

        languages = [LANGUAGES.get(name) for name in LANGUAGES.names()]
    if not languages:
        raise ValueError("no language adapters available; cannot index anything")

    policy = source_policy or SourcePolicy()
    inventory = prepare_sources(
        root,
        tuple(source_spec(language) for language in languages),
        policy=policy,
        excluded_roots=excluded_roots,
        progress=source_progress,
    )
    language_sources: dict[str, list[SourceFile]] = {}
    for file in inventory.files:
        language_sources.setdefault(file.language, []).append(file)

    stats = Stats()
    symbols: list[dict[str, Any]] = []
    indexed_files: list[_IndexedFile] = []
    sentences: list[list[str]] = []
    postings = PostingTable()
    graphs = {
        language.name: (
            None
            if isinstance(language, ProjectGraphDeriver)
            else GraphBuilder(language.container_kinds, _CALLABLE_KINDS)
        )
        for language in languages
    }

    for language in languages:
        _scan_language(
            root,
            language,
            symbols,
            indexed_files,
            sentences,
            postings,
            graphs[language.name],
            stats,
            progress,
            corpus_observer,
            language_sources.get(language.name, ()),
        )

    # File Elements follow every declaration so existing declaration IDs stay
    # stable. Their own order is language-independent and reproducible.
    stats.declarations = len(symbols)
    in_file_edges: list[dict[str, Any]] = []
    language_files: dict[str, list[IndexedSource]] = {}
    for record in sorted(indexed_files, key=lambda item: (item.path, item.language)):
        file_id = len(symbols) + 1
        symbols.append(
            {
                "symbol_id": file_id,
                "name": Path(record.path).name,
                "kind": "file",
                "file": record.path,
                "span": [1, record.lines],
                "signature": "",
                "container": "",
                "doc": "",
                "language": record.language,
                "modifiers": [],
                "parse_status": "recovered" if record.scan.diagnostics.items else "complete",
            }
        )
        postings.add_all(path_terms(record.path, split_identifier), file_id)
        in_file_edges.extend(
            {
                "source_id": declaration_id,
                "target_id": file_id,
                "kind": "in_file",
                "site": None,
                "confidence": 1.0,
                "provenance": "source_path",
            }
            for _, declaration_id in record.declarations
        )
        language_files.setdefault(record.language, []).append(
            IndexedSource(
                record.path,
                file_id,
                record.scan,
                tuple(IndexedDeclaration(i, record.path, d) for d, i in record.declarations),
            )
        )
        builder = graphs[record.language]
        if builder is not None:
            builder.observe_file(record.path, file_id, record.declarations, record.references)
    stats.languages = tuple(sorted(language_files))
    stats.symbols = len(symbols)
    if segment:
        stats.segmented = _segment_compounds(postings)

    graph_edges: list[dict[str, Any]] = []
    relation_edges: list[dict[str, object]] = []
    symbol_ids = {row["symbol_id"] for row in symbols}
    for language in languages:
        builder = graphs[language.name]
        if builder is not None:
            graph_edges += builder.build()
            stats.contains += builder.stats.contains
            stats.calls += builder.stats.calls
            stats.typed += builder.stats.typed
            stats.ambiguous += builder.stats.ambiguous
            stats.unresolved += builder.stats.unresolved
            stats.references += builder.stats.references
            stats.imports += builder.stats.imports
            stats.reference_ambiguous += builder.stats.reference_ambiguous
            stats.reference_unresolved += builder.stats.reference_unresolved
        files = tuple(language_files.get(language.name, ()))
        context = RelationContext(
            tuple(declaration for record in files for declaration in record.declarations), files
        )
        try:
            batch = (
                language.derive_graph(context)
                if isinstance(language, ProjectGraphDeriver)
                else language.derive_relations(context)
            )
            language_edges = build_relation_edges(batch.facts, symbol_ids=symbol_ids)
        except Exception as exc:  # noqa: BLE001 -- one relation pass must not sink the index
            stats.relation_failures += 1
            _log.warning(
                "%s relation derivation failed: %s: %s",
                language.name,
                type(exc).__name__,
                exc,
            )
        else:
            relation_edges.extend(language_edges)
            stats.relation_unresolved += batch.diagnostics.unresolved
            stats.relation_ambiguous += batch.diagnostics.ambiguous
            stats.relation_skipped += batch.diagnostics.skipped

    relation_keys = {(row["source_id"], row["target_id"], row["kind"]) for row in relation_edges}
    edges = deduplicate_edge_rows((*graph_edges, *relation_edges, *in_file_edges))
    for edge in edges:
        key = (edge["source_id"], edge["target_id"], edge["kind"])
        if key in relation_keys:
            kind = str(edge["kind"])
            stats.relation_counts[kind] = stats.relation_counts.get(kind, 0) + 1
    stats.edges = len(edges)

    flat = postings.flatten()
    stats.postings = postings.count()
    return BuildResult(
        payload={
            "source_scope": {**asdict(inventory.report), "policy": asdict(policy)},
            "symbols": symbols,
            "postings": flat,
            "edges": edges,
            "declaration_count": stats.declarations,
            "scan_diagnostics": {
                record.path: {
                    "items": [
                        {
                            "code": item.code,
                            "span": [
                                item.span.line,
                                item.span.column,
                                item.span.end_line,
                                item.span.end_column,
                            ],
                            "message": item.message,
                        }
                        for item in record.scan.diagnostics.items
                    ],
                    "recovered_declarations": record.scan.diagnostics.recovered_declarations,
                    "skipped_declarations": record.scan.diagnostics.skipped_declarations,
                }
                for record in indexed_files
                if record.scan.diagnostics.items
            },
        },
        sentences=sentences,
        stats=stats,
    )


def _scan_language(
    root: Path,
    language: Language,
    symbols: list[dict[str, Any]],
    indexed_files: list[_IndexedFile],
    sentences: list[list[str]],
    postings: PostingTable,
    graph: GraphBuilder | None,
    stats: Stats,
    progress: Callable[[int, int], None] | None,
    corpus_observer: Callable[[str, Sequence[Sequence[str]]], None] | None,
    files: Sequence[SourceFile],
) -> None:
    for file in files:
        path = root / file.path
        stats.files += 1
        relative = path.relative_to(root).as_posix()
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
            scan_result = (
                language.scan_file(source, path=relative)
                if isinstance(language, FileScanner)
                else language.scan(source)
            )
        except ParserUnavailableError:
            raise
        except Exception as exc:  # noqa: BLE001 -- one bad file must not halt the build
            stats.failed += 1
            _log.warning("skipped %s: %s", path, exc)
            continue

        if scan_result.diagnostics.items:
            stats.recovered_files += 1
        else:
            stats.complete_files += 1

        kept = [
            declaration
            for declaration in scan_result.declarations
            if declaration.kind in language.indexed_kinds and declaration.name
        ]
        file_sentences = list(corpus_sentences(kept))
        if corpus_observer is None:
            sentences.extend(file_sentences)
        else:
            corpus_observer(str(path.relative_to(root)), file_sentences)
        declarations: list[tuple[Declaration, int]] = []
        for declaration in kept:
            symbol_id = len(symbols) + 1
            symbols.append(_symbol_row(symbol_id, declaration, path, root, language.name))
            declarations.append((declaration, symbol_id))
            stats.annotations += len(declaration.annotations)
            postings.add_all(
                declaration_terms(declaration, split_identifier, language, file_path=relative),
                symbol_id,
            )
            if graph is not None:
                graph.observe(declaration, symbol_id)
        indexed_files.append(
            _IndexedFile(
                path=path.relative_to(root).as_posix(),
                language=language.name,
                lines=max(1, len(source.splitlines())),
                declarations=tuple(declarations),
                references=scan_result.references,
                scan=scan_result,
            )
        )
        if progress is not None and stats.files % 200 == 0:
            progress(stats.files, len(symbols))


def _segment_compounds(postings: PostingTable) -> int:
    """Split compound terms the delimiter left whole.

    The lexicon comes from the postings themselves -- every word the delimiter
    already produced, weighted by how many symbols carry it. A repository that
    writes `io` and `stat` throughout thereby says `iostat` is two words; one
    that never writes `stat` alone leaves it whole, which is the right answer
    *for that repository*.
    """
    splitter = Splitter(postings.vocabulary())
    return postings.refine(splitter.segment)


def _symbol_row(
    symbol_id: int, declaration: Declaration, path: Path, root: Path, language: str
) -> dict[str, Any]:
    return {
        "symbol_id": symbol_id,
        "name": declaration.name,
        "kind": declaration.kind,
        "file": str(path.relative_to(root)),
        "span": [declaration.line, declaration.end_line],
        "signature": declaration.signature,
        "container": declaration.container,
        "doc": declaration.doc[:DOC_KEEP_CHARS],
        "language": language,
        "modifiers": sorted(declaration.modifiers),
        "qualified_name": declaration.qualified_name,
        "parse_status": declaration.parse_status,
        "definition_line": (
            declaration.definition_span.line if declaration.definition_span else declaration.line
        ),
    }
