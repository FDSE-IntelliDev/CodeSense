"""Typed values at the source snapshot and external CLI boundaries."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class AgentTrace:
    """An isolated CLI transcript, captured before its temporary configuration is removed."""

    session_id: str
    status: str
    transcript: bytes | None = None
    error: str | None = None


@dataclass(frozen=True)
class CommandResult:
    """Raw pipes and process wall time, before decoding or scoring."""

    argv: tuple[str, ...]
    returncode: int
    stdout: bytes
    stderr: bytes
    elapsed: float
    agent_trace: AgentTrace | None = None


@dataclass(frozen=True)
class ClaudeHit:
    """One ranked code element, without a fabricated relevance score."""

    rank: int
    file: str
    name: str
    kind: str
    line: int
    end_line: int | None
    why: str


@dataclass(frozen=True)
class ClaudeRuntime:
    """CLI measurements; opaque provider metadata retains its original units."""

    usage: Mapping[str, object] | None
    model_usage: Mapping[str, object] | None
    duration_ms: float | None
    duration_api_ms: float | None
    num_turns: int | None
    cli_cost_usd_estimate: float | None
    session_id: str | None
    cli_subtype: str
    cli_is_error: bool


@dataclass(frozen=True)
class SnapshotSubmodule:
    """A recursively exported module, identified by its parent tree's gitlink."""

    path: str
    url: str
    commit: str


@dataclass(frozen=True)
class SnapshotInfo:
    """Verified immutable source identity, with preparation costs separated."""

    repo: str
    base_commit: str
    root: Path
    manifest_sha256: str
    reused: bool
    prepare_elapsed: float
    submodules: tuple[SnapshotSubmodule, ...] = ()
    include_test_files: bool = True
    source_scope_policy: str = "git-tracked-all"
    excluded_file_counts: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class ClaudeSearchResult:
    """Validated ranked answer and the original command evidence."""

    query: str
    hits: tuple[ClaudeHit, ...]
    runtime: ClaudeRuntime
    command: CommandResult
    prompt_version: str
    prompt_sha256: str
    runtime_prepare_elapsed: float = 0.0
    protocol_warnings: tuple[str, ...] = ()

    @property
    def search_elapsed(self) -> float:
        """Only the subprocess contributes to search latency."""
        return self.command.elapsed


class ClaudeError(Exception):
    """Classified failures retain partial command evidence and available usage."""

    def __init__(
        self,
        kind: str,
        message: str,
        *,
        command: CommandResult | None = None,
        runtime: ClaudeRuntime | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.command = command
        self.runtime = runtime
