"""Immutable objects at the external CodeGraph CLI boundary."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CommandResult:
    """Raw bytes and timing captured before any decoding or conversion."""

    argv: tuple[str, ...]
    returncode: int
    stdout: bytes
    stderr: bytes
    elapsed: float


@dataclass(frozen=True)
class CodeGraphHit:
    """One native result, retaining its original position and opaque ID."""

    rank: int
    symbol_id: str
    name: str
    kind: str
    file: str
    line: int
    score: float
    why: str = "CodeGraph native query"


@dataclass(frozen=True)
class CodeGraphSearchResult:
    """Normalized hits alongside the unmodified command evidence."""

    query: str
    hits: tuple[CodeGraphHit, ...]
    command: CommandResult
    route: str = "codegraph-search"

    @property
    def search_elapsed(self) -> float:
        """Only the CLI invocation contributes to search latency."""
        return self.command.elapsed


@dataclass(frozen=True)
class IndexInfo:
    """A checked-out source revision with a verified native index."""

    repo: str
    base_commit: str
    root: Path
    index_dir: Path
    tool_version: str
    reused: bool
    prepare_elapsed: float


class CodeGraphError(Exception):
    """A classified failure which retains any completed/partial CLI output."""

    def __init__(self, kind: str, message: str, *, command: CommandResult | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.command = command
