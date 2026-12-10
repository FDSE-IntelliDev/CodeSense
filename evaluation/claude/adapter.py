"""Execute one headless agent per query and retain raw process evidence."""

from __future__ import annotations

import hashlib
import os
import signal
import subprocess
import time
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

from .invocation import ClaudeInvocation, InvocationSpec
from .models import AgentTrace, ClaudeError, ClaudeSearchResult, CommandResult
from .projects import positive_timeout
from .protocol import PROMPT_VERSION, build_hit_schema, build_prompt, parse_result_with_warnings


class ClaudeAdapter:
    """Manage CLI version, process wall time, cancellation and protocol parsing."""

    def __init__(
        self, invocation: ClaudeInvocation, *, expected_version: str, query_timeout: float
    ) -> None:
        if not isinstance(expected_version, str) or not expected_version.strip():
            raise ValueError("an exact Claude version is required")
        self.invocation = invocation
        self.expected_version = expected_version
        self.query_timeout = positive_timeout(query_timeout)
        self._version: str | None = None

    def check_version(self) -> str:
        """Check once per adapter, without a model request or user configuration changes."""
        if self._version is not None:
            return self._version
        result = _execute((self.invocation.executable, "--version"), timeout=self.query_timeout)
        try:
            version = result.stdout.decode("utf-8").strip().split(" (", 1)[0]
        except UnicodeError as error:
            raise ClaudeError(
                "compatibility_error", "invalid CLI version output", command=result
            ) from error
        if result.returncode or version != self.expected_version:
            raise ClaudeError(
                "version_mismatch",
                "installed Claude version differs from expected version",
                command=result,
            )
        self._version = version
        return version

    def search(self, root: Path, query: str, limit: int) -> ClaudeSearchResult:
        """Preparation and decoding remain outside the subprocess search timer."""
        prompt = build_prompt(query, limit=limit)
        schema = build_hit_schema(limit=limit)
        self.check_version()
        preparing = time.perf_counter()
        with self.invocation.open(root, prompt, schema) as spec:
            prepare_elapsed = time.perf_counter() - preparing
            try:
                command = _execute(
                    spec.argv,
                    timeout=self.query_timeout,
                    root=spec.cwd,
                    env=dict(spec.env),
                    stdin=spec.stdin,
                )
            except ClaudeError as error:
                # Timeout/cancellation already reaped the child; preserve whatever it flushed.
                if error.command is not None:
                    error.command = replace(error.command, agent_trace=_capture_trace(spec))
                raise
            command = replace(command, agent_trace=_capture_trace(spec))
        hits, runtime, warnings = parse_result_with_warnings(command, root=root, limit=limit)
        return ClaudeSearchResult(
            query.strip(),
            hits,
            runtime,
            command,
            PROMPT_VERSION,
            hashlib.sha256(prompt.encode()).hexdigest(),
            prepare_elapsed,
            warnings,
        )


def _capture_trace(spec: InvocationSpec) -> AgentTrace:
    """Read only this query's UUID transcript, never copy config, history or symlink targets."""
    if "--no-session-persistence" in spec.argv:
        return AgentTrace(spec.session_id, "disabled")
    projects = spec.runtime_dir / "config" / "projects"
    try:
        if projects.is_symlink() or projects.parent.is_symlink():
            raise ValueError("session directory is a symlink")
        candidates = []
        if projects.is_dir():
            for directory in projects.iterdir():
                if directory.is_symlink():
                    raise ValueError("project session directory is a symlink")
                path = directory / f"{spec.session_id}.jsonl"
                if path.is_symlink():
                    raise ValueError("session transcript is a symlink")
                if path.is_file():
                    candidates.append(path)
        if len(candidates) != 1:
            raise ValueError("expected exactly one query session transcript")
        transcript = candidates[0].read_bytes()
        if not transcript:
            raise ValueError("session transcript is empty")
        return AgentTrace(spec.session_id, "captured", transcript)
    except (OSError, ValueError) as error:
        # Trace availability must not change retrieval success or mask its original failure.
        return AgentTrace(spec.session_id, "unavailable", error=str(error))


def _execute(
    argv: tuple[str, ...],
    *,
    timeout: float,
    root: Path | None = None,
    env: dict[str, str] | None = None,
    stdin: bytes = b"",
) -> CommandResult:
    """Always kill and reap the process group before releasing temporary state."""
    started = time.perf_counter()
    try:
        process = subprocess.Popen(
            argv,
            cwd=root,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            start_new_session=True,
        )
    except OSError as error:
        raise ClaudeError("cli_unavailable", "cannot start Claude executable") from error
    failure = None
    try:
        stdout, stderr = process.communicate(input=stdin, timeout=timeout)
    except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
        failure = "timeout" if isinstance(error, subprocess.TimeoutExpired) else "cancelled"
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        stdout, stderr = process.communicate()
    except BaseException:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        raise
    elapsed = time.perf_counter() - started
    command = CommandResult(argv, process.returncode, stdout, stderr, elapsed)
    if failure:
        raise ClaudeError(failure, f"Claude command {failure}", command=command)
    return command
