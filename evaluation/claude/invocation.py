"""Construct a reproducible CLI invocation without mutating personal Claude state."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import uuid
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

DISALLOWED_TOOLS = "WebSearch,WebFetch,Bash,PowerShell,Agent,Task,mcp__*,Edit,Write,NotebookEdit"


@dataclass(frozen=True)
class InvocationSpec:
    """Secret-bearing environment is deliberately excluded from representations."""

    argv: tuple[str, ...]
    cwd: Path
    env: Mapping[str, str] = field(repr=False)
    stdin: bytes
    runtime_dir: Path
    session_id: str


class ClaudeInvocation:
    """Own explicit model/provider parameters and per-query ephemeral configuration."""

    def __init__(
        self,
        *,
        executable: str,
        model: str,
        base_url: str,
        api_key: str,
        max_turns: int,
        runtime_root: Path,
        save_agent_trace: bool = True,
    ) -> None:
        if not isinstance(executable, str) or not executable.strip():
            raise ValueError("Claude executable is required")
        if model != "qwen3.7-plus":
            raise ValueError("this baseline requires qwen3.7-plus")
        parsed = urlsplit(base_url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("base_url must be an Anthropic-compatible HTTP(S) endpoint")
        if not isinstance(api_key, str) or not api_key.strip():
            raise ValueError("CODESENSE_API_KEY is required")
        if isinstance(max_turns, bool) or not isinstance(max_turns, int) or max_turns <= 0:
            raise ValueError("max_turns must be a positive integer")
        self.executable = (
            str(Path(executable).expanduser().resolve()) if os.sep in executable else executable
        )
        self.model, self.base_url = model, base_url.rstrip("/")
        self._api_key = api_key
        self.max_turns = max_turns
        if not isinstance(save_agent_trace, bool):
            raise ValueError("save_agent_trace must be a boolean")
        self.save_agent_trace = save_agent_trace
        if runtime_root.expanduser().is_symlink():
            raise ValueError("runtime root must not be a symlink")
        self.runtime_root = runtime_root.expanduser().resolve()

    @contextmanager
    def open(self, root: Path, prompt: str, schema: Mapping[str, object]):
        """Reap the subprocess before leaving this context and removing its state."""
        root = root.expanduser().resolve(strict=True)
        if not root.is_dir() or self.runtime_root.is_relative_to(root):
            raise ValueError("runtime state must be outside the source snapshot")
        self.runtime_root.mkdir(parents=True, exist_ok=True)
        directory = Path(tempfile.mkdtemp(prefix="query-", dir=self.runtime_root))
        session_id = str(uuid.uuid4())
        try:
            config, temporary = directory / "config", directory / "tmp"
            config.mkdir(mode=0o700)
            temporary.mkdir(mode=0o700)
            # Never inherit a subscription token, provider switch or memory/model override.
            env = {
                key: value
                for key, value in os.environ.items()
                if not key.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))
                and key not in {"CLAUDE_CONFIG_DIR", "CODESENSE_API_KEY"}
            }
            env.update(
                ANTHROPIC_API_KEY=self._api_key,
                ANTHROPIC_BASE_URL=self.base_url,
                CLAUDE_CODE_DISABLE_AUTO_MEMORY="1",
                CLAUDE_CONFIG_DIR=str(config),
                CLAUDE_CODE_TMPDIR=str(temporary),
                TMPDIR=str(temporary),
                GIT_CEILING_DIRECTORIES=str(root.parent),
                CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            )
            settings = {
                "autoMemoryEnabled": False,
                "permissions": {"blockReadsOutsideWorkingDirectories": True},
            }
            argv = (
                self.executable,
                "--print",
                "--model",
                self.model,
                "--safe-mode",
                "--restricted",
                "--setting-sources",
                "",
                "--session-id",
                session_id,
                *(("--no-session-persistence",) if not self.save_agent_trace else ()),
                "--disable-slash-commands",
                "--no-chrome",
                "--strict-mcp-config",
                "--mcp-config",
                '{"mcpServers":{}}',
                "--disallowedTools",
                DISALLOWED_TOOLS,
                "--permission-mode",
                "dontAsk",
                "--permission-prompts",
                "none",
                "--settings",
                json.dumps(settings, separators=(",", ":")),
                "--max-turns",
                str(self.max_turns),
                "--output-format",
                "json",
                "--json-schema",
                json.dumps(dict(schema)),
            )
            yield InvocationSpec(argv, root, env, prompt.encode("utf-8"), directory, session_id)
        finally:
            shutil.rmtree(directory)
