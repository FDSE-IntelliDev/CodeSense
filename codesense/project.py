"""The end-to-end entry point: a repository in, searchable results out.

    from codesense import Project

    project = Project.build("~/src/netty", index_dir="~/.codesense/netty")
    print(project.search("backpressure when the write buffer fills up").explain())

    project = Project.open("~/.codesense/netty")   # later, without rebuilding

`build` runs four stages, and the split between them is about cost, not tidiness:

    scan       tree-sitter over every Java file -- minutes on a large repo
    index      symbols, postings, edges                (same pass as scan)
    ground     abbreviation rules, optionally vectors  (seconds to ~an hour)
    save       one directory, reloadable in seconds

**Grounding is a build-time stage whose output is a few hundred KB.** Search
loads the index and the grounding table; it never loads a 7GB vector model.
That is what makes `open` fast enough to be worth having.

Everything is a parameter. Nothing here reads a config file, because a config
file becomes a second source of truth and "which value is actually in effect"
stops being answerable. The one exception is the API key, which cannot be a
command-line argument without landing in shell history.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from codesense.index import _EXPANSION_FILE, _INDEX_FILE, _META_FILE, Index, IndexMeta
from codesense.lang import adapter_versions
from codesense.search import SearchResult, representative_vocabulary, search
from codesense.source.models import SourcePolicy, SourceProgress

__all__ = ["Project"]

_log = logging.getLogger(__name__)


class _Default:
    """Marks "the caller said nothing", which differs from "the caller said no".

    ``index_dir=None`` means build in memory and save nothing; omitting it
    means save beside the source. A plain None default cannot express both.
    """

    def __repr__(self) -> str:
        return "<default>"


DEFAULT = _Default()

#: Vocabulary handed to the model. Enough for it to see the domain, small
#: enough to leave room for the operator spec in the same prompt.
DEFAULT_VOCAB = 1200
DEFAULT_VOCAB_MIN_DF = 2


class Project:
    """An indexed repository you can query.

    Construct with `build` (from source) or `open` (from a saved index). The
    constructor takes an already-loaded `Index`, so tests can build one in
    memory without touching disk.
    """

    def __init__(
        self,
        index: Index,
        *,
        llm: Any = None,
        vocab_size: int = DEFAULT_VOCAB,
        vocab_min_df: int = DEFAULT_VOCAB_MIN_DF,
    ) -> None:
        if vocab_size < 0:
            raise ValueError("vocab_size must be non-negative")
        if vocab_min_df < 1:
            raise ValueError("vocab_min_df must be at least 1")
        self.index = index
        self.llm = llm
        self._vocab_size = vocab_size
        self._vocab_min_df = vocab_min_df
        self._context: Any = None
        self._vocabulary: list[tuple[str, int]] | None = None

    # -- construction ----------------------------------------------------

    @classmethod
    def build(
        cls,
        root: Path | str,
        *,
        index_dir: Path | str | None | _Default = DEFAULT,
        strategy: str = "lexical",
        model_path: Path | str | None = None,
        finetune_profile: str = "lightweight",
        memory_budget_mb: int = 2048,
        epochs: int = 2,
        workers: int = 8,
        allow_unsafe_full: bool = False,
        preserve_full_model: bool = False,
        strict_profile: bool = False,
        llm: Any = None,
        vocab_size: int = DEFAULT_VOCAB,
        vocab_min_df: int = DEFAULT_VOCAB_MIN_DF,
        name: str = "",
        commit: str = "",
        verbose: bool = True,
        source_policy: SourcePolicy | None = None,
        source_progress: SourceProgress | None = None,
        **grounding: Any,
    ) -> Project:
        """Scan a repository and build an index.

        ``strategy`` selects grounding. ``finetune`` defaults to a compact
        model directory; ``full_force`` and ``warn_full`` take a FastText
        ``.bin`` instead. See `codesense.indexing.grounding` for the trade-offs.

        ``index_dir`` defaults to ``<root>/.codesense``. Passing None for it
        explicitly is not the same as omitting it -- None means build in memory
        and save nothing.

        ``commit`` records the repository revision being indexed so a caller can
        later refuse to reuse an index whose commit no longer matches its
        checkout. It is metadata only; nothing here verifies it against git.
        """
        from codesense.indexing.finetune import FinetuneConfig
        from codesense.indexing.finetune.corpus import CorpusStore
        from codesense.indexing.grounding import GroundingConfig, ground_vocabulary_result
        from codesense.indexing.pipeline import build_index

        source = Path(root).expanduser().resolve()
        if not source.is_dir():
            raise NotADirectoryError(f"{source} is not a directory")
        project_name = name or source.name
        target = _default_dir(source) if isinstance(index_dir, _Default) else index_dir
        destination = Path(target).expanduser().resolve() if target is not None else None

        temporary: TemporaryDirectory[str] | None = None
        corpus: CorpusStore | None = None
        finetune: FinetuneConfig | None = None
        if strategy == "finetune":
            if finetune_profile == "warn_full":
                _log.warning("warn_full may require 15-25GB RAM")
            temporary = TemporaryDirectory(prefix="codesense-finetune-")
            corpus = CorpusStore(Path(temporary.name) / "corpus.jsonl")
            finetune = FinetuneConfig(
                profile=finetune_profile,
                model_path=Path(model_path).expanduser() if model_path else None,
                artifact_dir=destination or Path(temporary.name) / "index",
                memory_budget_mb=memory_budget_mb,
                epochs=epochs,
                workers=workers,
                allow_unsafe_full=allow_unsafe_full,
                preserve_full_model=preserve_full_model,
                strict_profile=strict_profile,
            )

        report = _reporter(verbose)
        report(f"scanning {source} ...")
        excluded = ()
        if destination == source:
            # The root itself is source, only the three actual artifacts are output.
            excluded = tuple(source / name for name in (_INDEX_FILE, _META_FILE, _EXPANSION_FILE))
        elif destination is not None and destination.is_relative_to(source):
            excluded = (destination,)
        result = build_index(
            source,
            progress=lambda files, symbols: report(f"  {files} files, {symbols} symbols ..."),
            corpus_observer=corpus.append if corpus is not None else None,
            source_policy=source_policy,
            source_progress=source_progress,
            excluded_roots=excluded,
        )
        for diagnostic in result.payload.get("source_scope", {}).get("diagnostics", ()):
            _log.warning(
                "source scope: %s: %s: %s",
                diagnostic["path"],
                diagnostic["code"],
                diagnostic["message"],
            )
        stats = result.stats
        report(
            f"  {stats.files} files -> {stats.symbols:,} symbols, "
            f"{stats.postings:,} postings, {stats.edges:,} edges"
            + (f" ({stats.failed} files failed to parse)" if stats.failed else "")
        )

        index = Index(
            meta=IndexMeta(
                project=project_name,
                root=str(source),
                built_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                commit=commit,
                symbols=stats.symbols,
                declarations=stats.declarations,
                files=stats.symbols - stats.declarations,
                postings=stats.postings,
                edges=stats.edges,
                language=", ".join(stats.languages),
                parser_versions=adapter_versions(stats.languages),
            ),
            payload=result.payload,
        )

        report(f"grounding vocabulary ({strategy}) ...")
        config = GroundingConfig(
            strategy=strategy,
            model_path=Path(model_path).expanduser() if model_path else None,
            epochs=epochs,
            workers=workers,
            **grounding,
        )
        outcome = ground_vocabulary_result(
            dict(index.vocabulary()),
            stats.declarations,
            config=config,
            sentences=corpus or result.sentences,
            finetune_config=finetune,
        )
        index.expansion = outcome.table
        index.meta = _with_grounding(index.meta, len(index.expansion), outcome)
        report(f"  {len(index.expansion):,} general words mapped onto project spellings")
        if temporary is not None:
            temporary.cleanup()

        if destination is not None:
            saved = index.save(destination)
            report(f"saved to {saved}")
        return cls(
            index,
            llm=llm,
            vocab_size=vocab_size,
            vocab_min_df=vocab_min_df,
        )

    @classmethod
    def open(
        cls,
        index_dir: Path | str,
        *,
        llm: Any = None,
        vocab_size: int = DEFAULT_VOCAB,
        vocab_min_df: int = DEFAULT_VOCAB_MIN_DF,
    ) -> Project:
        """Reopen a saved index. Seconds, not minutes."""
        return cls(
            Index.load(Path(index_dir).expanduser()),
            llm=llm,
            vocab_size=vocab_size,
            vocab_min_df=vocab_min_df,
        )

    # -- querying --------------------------------------------------------

    def search(
        self,
        query: str,
        *,
        route: str = "codegen",
        limit: int = 20,
        target: str | Sequence[str] | None = None,
        trace: bool = True,
        **kwargs: Any,
    ) -> SearchResult:
        """Run a query, printing stage progress unless ``trace=False``."""
        if "source_root" not in kwargs and self.index.meta.root:
            kwargs["source_root"] = Path(self.index.meta.root)
        result = search(
            query,
            self.context,
            project=self.index.meta.project,
            vocabulary=self.vocabulary,
            llm=self.llm,
            route=route,
            limit=limit,
            target=target,
            trace=trace,
            **kwargs,
        )
        # Persisted scope warnings remain visible even when a query has no hits.
        for diagnostic in self.index.payload.get("source_scope", {}).get("diagnostics", ()):
            note = (
                f"source scope: {diagnostic['path']}: {diagnostic['code']}: {diagnostic['message']}"
            )
            if note not in result.notes:
                result.notes.append(note)
        return result

    @property
    def context(self) -> Any:
        """The evaluation context, built once and reused.

        Lazy because building it materialises every symbol and posting, which
        is seconds and hundreds of megabytes on a large project -- too much to
        spend if the caller only wanted `meta`.
        """
        if self._context is None:
            self._context = self.index.to_context(**self._context_overrides())
        return self._context

    @property
    def vocabulary(self) -> list[tuple[str, int]]:
        """The project's terms with df, commonest first."""
        if self._vocabulary is None:
            self._vocabulary = representative_vocabulary(
                self.index.vocabulary(),
                limit=self._vocab_size,
                min_df=self._vocab_min_df,
            )
        return self._vocabulary

    def _context_overrides(self) -> dict[str, Any]:
        """Inject the judge only when an LLM is configured.

        Without one the context keeps its `NullJudge`, so `intent`'s fallback
        path is genuinely exercised rather than crashing.
        """
        if self.llm is None:
            return {}
        from codesense.llm import OpenAICompatibleJudge

        return {"judge": OpenAICompatibleJudge(self.llm)}

    # -- introspection ---------------------------------------------------

    def describe(self) -> str:
        return self.index.meta.describe()

    def __len__(self) -> int:
        return len(self.index)

    def __repr__(self) -> str:
        return f"Project({self.index.meta.project!r}, {len(self):,} symbols)"


def _default_dir(source: Path) -> Path:
    return source / ".codesense"


def _with_grounding(meta: IndexMeta, grounded: int, outcome: Any) -> IndexMeta:
    from dataclasses import replace

    return replace(
        meta,
        grounded_terms=grounded,
        grounding_profile=outcome.profile,
        grounding_status=outcome.status,
        grounding_reason=outcome.reason,
    )


def _reporter(verbose: bool):  # type: ignore[no-untyped-def]
    """Progress goes to stdout, not the log.

    A build takes minutes and the person who started it is watching a terminal;
    routing that through logging means they see nothing unless they configured
    a handler first.
    """
    if not verbose:
        return lambda message: None
    return lambda message: print(message, flush=True)
