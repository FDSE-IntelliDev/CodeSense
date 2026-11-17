"""Invoke the original CodeGraph CLI without shell evaluation or reranking."""

from __future__ import annotations

import json
import math
import os
import signal
import subprocess
import time
from contextlib import suppress
from pathlib import Path

from .models import CodeGraphError, CodeGraphHit, CodeGraphSearchResult, CommandResult


def positive_timeout(value: float) -> float:
    """Reject unbounded, boolean and nonpositive command budgets."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("timeout must be a finite positive number")
    if not math.isfinite(value) or value <= 0:
        raise ValueError("timeout must be a finite positive number")
    return float(value)


class CodeGraphAdapter:
    """Manage one executable's command protocol, timing and JSON conversion."""

    def __init__(self, executable: str, *, query_timeout: float, index_timeout: float) -> None:
        if not isinstance(executable, str) or not executable.strip():
            raise ValueError("CodeGraph executable is required")
        self.executable = executable
        self.query_timeout = positive_timeout(query_timeout)
        self.index_timeout = positive_timeout(index_timeout)

    def read_version(self) -> str:
        """Read the installed version during preparation, never per query."""
        result = self._execute(("--version",), timeout=self.query_timeout)
        try:
            version = result.stdout.decode("utf-8").strip()
        except UnicodeDecodeError as exc:
            raise CodeGraphError(
                "protocol_error", "invalid version output", command=result
            ) from exc
        if not version:
            raise CodeGraphError("protocol_error", "empty version output", command=result)
        return version

    def initialize(self, root: Path) -> CommandResult:
        """Build the native .codegraph index inside the shared project checkout."""
        return self._execute(
            ("init", str(root), "--yes"),
            root=root,
            timeout=self.index_timeout,
        )

    def reindex(self, root: Path) -> CommandResult:
        """Explicitly rebuild an adapter-managed native index."""
        return self._execute(("index", str(root), "--quiet"), root=root, timeout=self.index_timeout)

    def status(self, root: Path) -> CommandResult:
        """Inspect index readiness outside the timed retrieval phase."""
        return self._execute(("status", str(root), "--json"), root=root, timeout=self.index_timeout)

    def search(self, root: Path, query: str, limit: int) -> CodeGraphSearchResult:
        """Time only the original command, then validate its complete result."""
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be nonempty")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError("limit must be a positive integer")
        root = root.expanduser().resolve()
        query = query.strip()
        command = self._execute(
            ("query", "--path", str(root), "--limit", str(limit), "--json", "--", query),
            root=root,
            timeout=self.query_timeout,
        )
        # The command timer is already stopped before decoding, JSON parsing or filesystem checks.
        try:
            rows = json.loads(command.stdout.decode("utf-8"))
            if not isinstance(rows, list) or len(rows) > limit:
                raise ValueError("expected a JSON array with no more than limit rows")
            hits = tuple(_parse_hit(row, rank, root) for rank, row in enumerate(rows, 1))
        except (ValueError, TypeError, KeyError, OSError, OverflowError) as exc:
            raise CodeGraphError("protocol_error", str(exc), command=command) from exc
        return CodeGraphSearchResult(query, hits, command)

    def _execute(
        self, arguments: tuple[str, ...], *, timeout: float, root: Path | None = None
    ) -> CommandResult:
        """Capture raw pipes, always reaping the process group on interruption."""
        executable = self.executable
        if os.sep in executable:
            executable = str(Path(executable).expanduser().resolve())
        argv = (executable, *arguments)
        started = time.perf_counter()
        try:
            process = subprocess.Popen(
                argv,
                cwd=root,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                start_new_session=True,
            )
        except OSError as exc:
            raise CodeGraphError("cli_unavailable", f"cannot execute {executable}: {exc}") from exc
        failure = None
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            failure = "timeout" if isinstance(exc, subprocess.TimeoutExpired) else "cancelled"
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            stdout, stderr = process.communicate()
        except BaseException:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            raise
        elapsed = time.perf_counter() - started
        result = CommandResult(argv, process.returncode, stdout, stderr, elapsed)
        if failure:
            raise CodeGraphError(failure, f"CodeGraph command {failure}", command=result)
        if result.returncode:
            raise CodeGraphError(
                "command_error", f"CodeGraph exited with status {result.returncode}", command=result
            )
        return result


def _parse_hit(row: object, rank: int, root: Path) -> CodeGraphHit:
    """Validate one row atomically, preserving native kind, score and order."""
    if not isinstance(row, dict) or not isinstance(row.get("node"), dict):
        raise ValueError("each result needs a node object")
    node = row["node"]
    for key in ("id", "name", "kind", "filePath"):
        if not isinstance(node.get(key), str) or not node[key].strip():
            raise ValueError(f"node.{key} must be a nonempty string")
    line = node.get("startLine")
    if isinstance(line, bool) or not isinstance(line, int) or line <= 0:
        raise ValueError("node.startLine must be a positive integer")
    score = row.get("score")
    if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
        raise ValueError("score must be a finite number")
    path = Path(node["filePath"].replace("\\", "/"))
    path = (root / path).resolve()
    relative = path.relative_to(root).as_posix()
    if not path.is_file():
        raise ValueError(f"hit points to missing file: {relative}")
    return CodeGraphHit(rank, node["id"], node["name"], node["kind"], relative, line, float(score))
