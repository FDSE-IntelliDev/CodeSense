"""Read Git clues and perform narrowly scoped, non-interactive initialization."""

from __future__ import annotations

import os
import posixpath
import re
import signal
import subprocess
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import urlsplit, urlunsplit

from codesense.source.models import RuleSource, SourceDiagnostic


def redact(text: str) -> str:
    """Remove URL credentials and common credential assignments before reporting."""
    text = re.sub(r"(\w+://)[^/\s@]+@", r"\1<redacted>@", text)
    return re.sub(
        r"(?i)((?:token|password|api[_-]?key|authorization)[=:]\s*)[^\s&]+", r"\1<redacted>", text
    )


@dataclass(frozen=True)
class GitResult:
    argv: tuple[str, ...]
    returncode: int
    stdout: bytes
    stderr: bytes


@dataclass(frozen=True)
class GitContext:
    worktree: Path
    prefix: str
    ignore_sources: tuple[RuleSource, ...]


@dataclass(frozen=True)
class SubmoduleRef:
    parent: Path
    local_path: str
    path: str
    expected_commit: str
    url: str


class GitContextMismatchError(ValueError):
    """A nested marker must not silently inherit a different repository's rules."""

    def __init__(self, path: Path, expected: Path, actual: Path | None) -> None:
        self.path, self.expected, self.actual = path, expected, actual
        super().__init__(f"Git worktree mismatch: expected {expected}, got {actual}")


class TransportDeniedError(ValueError):
    """The requested address cannot be used by the configured Git transport policy."""


class GitClient:
    """Git subprocess policy; local transports are opt-in for controlled fixtures."""

    def __init__(self, *, allow_file_transport: bool = False) -> None:
        self.allow_file_transport = allow_file_transport

    def run(self, repo: Path, args: Sequence[str], *, timeout: float) -> GitResult:
        env = dict(os.environ)
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
            env.pop(key, None)
        env["GIT_TERMINAL_PROMPT"] = "0"
        with tempfile.TemporaryDirectory(prefix="codesense-empty-hooks-") as hooks:
            policies = ["-c", f"core.hooksPath={hooks}", "-c", "protocol.allow=never"]
            for protocol in ("http", "https", "ssh", "git"):
                policies.extend(("-c", f"protocol.{protocol}.allow=always"))
            policies.extend(
                (
                    "-c",
                    "protocol.ext.allow=never",
                    "-c",
                    f"protocol.file.allow={'always' if self.allow_file_transport else 'never'}",
                )
            )
            argv = ("git", *policies, "-C", str(repo), *args)
            process = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                start_new_session=os.name == "posix",
            )
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except BaseException as exc:
                # Cancel descendants as well as the git wrapper (SSH/remote helpers).
                try:
                    if os.name == "posix":
                        os.killpg(process.pid, signal.SIGKILL)
                    else:
                        process.kill()
                except ProcessLookupError:
                    pass
                stdout, stderr = process.communicate()
                if isinstance(exc, subprocess.TimeoutExpired):
                    exc.output, exc.stderr = stdout, stderr
                raise
            return GitResult(tuple(argv), process.returncode, stdout, stderr)

    def validate_submodule_transport(self, url: str) -> None:
        """Preflight without a process or filesystem mutation; recheck at the write boundary."""
        if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*::", url):
            raise TransportDeniedError("submodule transport helper is not allowed")
        _check_url_structure(url)
        scheme = urlsplit(url).scheme.lower()
        scp = bool(re.match(r"^(?:[^/@:\s]+@)?[^/:\s]+:(?!//)", url)) and len(scheme) != 1
        if (
            scheme not in ("http", "https", "ssh", "git")
            and not (scp and scheme not in ("ext", "file"))
            and not (self.allow_file_transport and (not scheme or scheme == "file"))
        ):
            raise TransportDeniedError("submodule transport is not allowed")

    def initialize_submodule(self, ref: SubmoduleRef, *, timeout: float) -> GitResult:
        """Caller must recheck emptiness and bounds under its preparation lock."""
        self.validate_submodule_transport(ref.url)
        return self.run(
            ref.parent,
            ("submodule", "update", "--init", "--checkout", "--", ref.local_path),
            timeout=timeout,
        )


def _text(client: GitClient, root: Path, args: Sequence[str], deadline: float) -> str:
    """Optional Git keys use an empty string; every command shares the caller deadline."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired(("git", *args), 0)
    result = client.run(root, args, timeout=remaining)
    if result.returncode:
        return ""
    return result.stdout.decode("utf-8", errors="replace").strip()


def _rule_source(path: Path, base: Path, root: Path, origin: str) -> RuleSource | None:
    """Retain a rule's native matching base instead of rewriting its patterns."""
    if not path.is_file():
        return None
    return RuleSource(
        origin,
        os.path.relpath(base, root),
        tuple(path.read_text(encoding="utf-8", errors="replace").splitlines()),
    )


def read_git_context(
    root: Path, *, client: GitClient, timeout: float, expected_worktree: Path | None = None
) -> GitContext | None:
    """No repository or no executable is normal for a local source directory."""
    root = root.resolve()
    deadline = time.monotonic() + timeout
    try:
        top = _text(client, root, ("rev-parse", "--show-toplevel"), deadline)
        expected = expected_worktree.resolve() if expected_worktree is not None else None
        actual = Path(top).resolve() if top else None
        if expected is not None and actual != expected and (top or (root / ".git").exists()):
            raise GitContextMismatchError(root, expected, actual)
        if not top:
            return None
        worktree = Path(top).resolve()
        prefix = root.relative_to(worktree).as_posix()
        sources = []
        global_path = _text(
            client, root, ("config", "--path", "--get", "core.excludesFile"), deadline
        )
        if not global_path:
            global_path = str(
                Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "git/ignore"
            )
        global_file = Path(global_path).expanduser()
        if not global_file.is_absolute():
            global_file = root / global_file
        source = _rule_source(global_file, worktree, root, "git-global-exclude")
        if source:
            sources.append(source)
        info = _text(client, root, ("rev-parse", "--git-path", "info/exclude"), deadline)
        if info:
            info_path = Path(info) if Path(info).is_absolute() else root / info
            source = _rule_source(info_path, worktree, root, "git-info-exclude")
            if source:
                sources.append(source)
        ancestor = worktree
        for part in () if prefix == "." else Path(prefix).parts:
            source = _rule_source(
                ancestor / ".gitignore",
                ancestor,
                root,
                f"git-ancestor:{os.path.relpath(ancestor, root)}/.gitignore",
            )
            if source:
                sources.append(source)
            ancestor /= part
        return GitContext(worktree, "" if prefix == "." else prefix, tuple(sources))
    except FileNotFoundError:
        return None


def _check_url_structure(url: str) -> str:
    """A permitted protocol alone does not make an incomplete address usable metadata."""
    parsed = urlsplit(url)
    if parsed.scheme.lower() in ("http", "https", "ssh", "git"):
        if not parsed.hostname:
            raise ValueError("network submodule URL has no hostname")
        _ = parsed.port  # Access validates malformed or out-of-range port numbers.
    return url


def resolve_submodule_url(raw_url: str, parent_remote: str | None) -> str:
    """Git resolves ./ and ../ against the repository URL as a directory."""
    if not raw_url.startswith(("./", "../")):
        return _check_url_structure(raw_url)
    if not parent_remote:
        raise ValueError("relative submodule URL has no default remote")
    parsed = urlsplit(parent_remote)
    if "://" in parent_remote:
        return _check_url_structure(
            urlunsplit(
                (
                    parsed.scheme,
                    parsed.netloc,
                    posixpath.normpath(f"{parsed.path}/{raw_url}"),
                    "",
                    "",
                )
            )
        )
    if re.match(r"^(?:[^/@:\s]+@)?[^/:\s]+:(?!//)", parent_remote):
        host, path = parent_remote.split(":", 1)
        return f"{host}:{posixpath.normpath(f'{path}/{raw_url}')}"
    return posixpath.normpath(f"{parent_remote}/{raw_url}")


def _submodule_path(root: Path, repo: Path, local_path: str) -> str | None:
    """Validate the declaration in its parent coordinates before selecting a root."""
    logical = PurePosixPath(local_path.replace("\\", "/"))
    if (
        not local_path.strip()
        or logical == PurePosixPath(".")
        or logical.is_absolute()
        or PureWindowsPath(local_path).drive
        or ".." in logical.parts
    ):
        raise ValueError("Submodule path must be a nonempty repository descendant")
    target = repo / logical
    resolved = target.resolve()
    if not resolved.is_relative_to(repo.resolve()):
        raise ValueError("Submodule path resolves outside its parent repository")
    try:
        relative = target.relative_to(root).as_posix()
    except ValueError:
        return None
    if relative == ".":
        return None  # A valid module can be the user-selected root, never a nested target.
    if not resolved.is_relative_to(root):
        raise ValueError("Submodule path resolves outside the selected source root")
    return relative


def read_submodules(
    root: Path, context: GitContext, *, client: GitClient, timeout: float
) -> tuple[tuple[SubmoduleRef, ...], tuple[SourceDiagnostic, ...]]:
    """Join stage-0 gitlinks with working .gitmodules and local URL overrides."""
    deadline = time.monotonic() + timeout
    repo = context.worktree
    result = client.run(repo, ("ls-files", "--stage", "-z"), timeout=timeout)
    if result.returncode:
        return (), (
            SourceDiagnostic(
                "", "metadata", "git_index_failed", redact(result.stderr.decode(errors="replace"))
            ),
        )
    mapping = {}
    modules = repo / ".gitmodules"
    if modules.is_file() and not modules.is_symlink():
        raw = _text(
            client,
            repo,
            ("config", "--null", "--file", str(modules), "--get-regexp", r"^submodule\..*\.path$"),
            deadline,
        )
        for item in raw.split("\0"):
            if "\n" in item:
                key, path = item.split("\n", 1)
                mapping[path] = key[len("submodule.") : -len(".path")]
    branch = _text(client, repo, ("symbolic-ref", "--quiet", "--short", "HEAD"), deadline)
    remote = (
        _text(client, repo, ("config", "--get", f"branch.{branch}.remote"), deadline)
        if branch
        else ""
    )
    remote = remote or "origin"
    parent_url = (
        str(repo)
        if remote == "."
        else _text(client, repo, ("config", "--get", f"remote.{remote}.url"), deadline)
    )
    refs, diagnostics = [], []
    linked_paths = set()

    def selected_path(local_path: str) -> str | None:
        """Both gitlinks and metadata-only declarations use the same validation."""
        try:
            return _submodule_path(root.resolve(), repo, local_path)
        except (ValueError, OSError, RuntimeError) as exc:
            diagnostics.append(
                SourceDiagnostic(local_path, "metadata", "invalid_submodule_path", redact(str(exc)))
            )
            return None

    for entry in result.stdout.decode("utf-8", errors="surrogateescape").split("\0"):
        if not entry:
            continue
        header, local_path = entry.split("\t", 1)
        mode, commit, stage = header.split()
        if mode != "160000":
            continue
        linked_paths.add(local_path)
        relative = selected_path(local_path)
        if relative is None:
            continue
        name = mapping.get(local_path)
        url = ""
        reasons = []
        if name and stage == "0":
            url = _text(client, repo, ("config", "--get", f"submodule.{name}.url"), deadline)
            url = url or _text(
                client,
                repo,
                ("config", "--file", str(modules), "--get", f"submodule.{name}.url"),
                deadline,
            )
            try:
                url = resolve_submodule_url(url, parent_url or None)
            except ValueError as exc:
                url = ""
                reasons.append(str(exc))
        if not name or not url or stage != "0":
            diagnostics.append(
                SourceDiagnostic(
                    relative,
                    "metadata",
                    "metadata_insufficient",
                    "; ".join(reasons)
                    if reasons
                    else "submodule mapping, URL or stage-0 pin unavailable",
                )
            )
        refs.append(SubmoduleRef(repo, local_path, relative, commit if stage == "0" else "", url))
    for local_path in mapping.keys() - linked_paths:
        relative = selected_path(local_path)
        if relative is None:
            continue
        diagnostics.append(
            SourceDiagnostic(
                relative,
                "metadata",
                "metadata_insufficient",
                "Declared module has no gitlink pin; no version is guessed.",
            )
        )
        refs.append(SubmoduleRef(repo, local_path, relative, "", ""))
    return tuple(refs), tuple(diagnostics)
