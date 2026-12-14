"""Prepare native indexes in shared revision-pinned evaluation checkouts."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from codesense.lang.paths import is_test_source
from codesense.source.models import SourcePolicy, SourceRules, SourceSpec
from codesense.source.scope import SourceScope
from evaluation.repo_cache import resolve_repo
from evaluation.rescore import write_json

from .adapter import CodeGraphAdapter
from .models import CodeGraphError, IndexInfo

VALID_SOURCE_SCOPES = ("native", "aligned")
SOURCE_SCOPE_POLICY_PROD = "codesense-default:2"


def contained_path(path: Path, parent: Path) -> Path:
    """Resolve symlinks before enforcing the dedicated baseline data boundary."""
    resolved = path.expanduser().resolve()
    if resolved == parent or not resolved.is_relative_to(parent):
        raise ValueError(f"path must be inside {parent}: {resolved}")
    return resolved


class CodeGraphIndexManager:
    """Cache preparation outcomes per revision and persist successful index identities."""

    def __init__(
        self,
        adapter: CodeGraphAdapter,
        *,
        data_root: Path,
        projects_dir: Path,
        expected_version: str,
        source_scope: str = "native",
    ) -> None:
        if not isinstance(expected_version, str) or not expected_version.strip():
            raise ValueError("CODEGRAPH_VERSION must name the installed exact version")
        if source_scope not in VALID_SOURCE_SCOPES:
            raise ValueError("unknown source_scope")
        self.source_scope = source_scope
        self.adapter = adapter
        self.data_root = data_root.expanduser().resolve()
        # Source caches may be shared under evaluation; tool metadata stays local.
        self.projects_dir = contained_path(projects_dir, self.data_root.parent)
        self.expected_version = expected_version.strip()
        self._version_checked = False
        self._cache: dict[tuple[str, str, str], IndexInfo | CodeGraphError] = {}

    def check_version(self) -> None:
        """Verify the executable once per run, outside online command timing."""
        if not self._version_checked:
            actual = self.adapter.read_version()
            if actual != self.expected_version:
                raise CodeGraphError(
                    "version_mismatch", f"expected CodeGraph {self.expected_version}, got {actual}"
                )
            self._version_checked = True

    def prepare(self, repo: str, base_commit: str, *, rebuild: bool = False) -> IndexInfo:
        """Resolve only safe cache paths, verify Git identity, then build or reuse."""
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise CodeGraphError("input_error", "invalid owner/repository")
        if not re.fullmatch(r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})", base_commit):
            raise CodeGraphError("input_error", "base_commit must be a full Git commit hash")
        key = (repo, base_commit.lower(), self.source_scope)
        cached = self._cache.get(key)
        if isinstance(cached, CodeGraphError):
            raise cached
        if cached is not None:
            return cached
        started = time.perf_counter()
        try:
            self.check_version()
            # Validate the predicted path before repo_cache can clone into it.
            name = f"{repo.replace('/', '__')}__{key[1]}"
            target = contained_path(self.projects_dir / name, self.projects_dir)
            root = resolve_repo(repo, key[1], self.projects_dir)
            root = contained_path(root, self.projects_dir)
            if root != target:
                raise ValueError("checkout resolved to an unexpected location")
            self._verify_source(root, key[1])
            info = self._prepare_index(repo, key[1], root, rebuild, started)
        except CodeGraphError as exc:
            self._cache[key] = exc
            raise
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            error = CodeGraphError("checkout_error", str(exc))
            self._cache[key] = error
            raise error from exc
        self._cache[key] = info
        return info

    def _verify_source(self, root: Path, commit: str) -> None:
        """Do not trust directory names or inherit the enclosing CodeSense Git root."""

        def git(*args: str) -> str:
            return subprocess.check_output(
                ["git", "-C", str(root), *args],
                text=True,
                stderr=subprocess.PIPE,
                timeout=self.adapter.index_timeout,
            ).strip()

        if Path(git("rev-parse", "--show-toplevel")).resolve() != root:
            raise ValueError("target is not an independent Git checkout")
        if git("rev-parse", "HEAD").lower() != commit:
            raise ValueError("cached checkout HEAD does not match base_commit")
        # Native initialization may add .codegraph/.gitignore; it is not source.
        changes = git("status", "--porcelain", "--untracked-files=all")
        for line in changes.splitlines():
            if line.startswith("?? .codegraph/"):
                continue
            if line:
                raise ValueError(f"source checkout has uncommitted changes: {line}")

    def _aligned_source(self, checkout: Path):
        """Publish a filtered tracked tree without touching the native checkout."""
        parent = contained_path(self.data_root / ".aligned_sources", self.data_root)
        parent.mkdir(parents=True, exist_ok=True)
        root = contained_path(parent / checkout.name, parent)
        if root != parent / checkout.name:
            raise ValueError("unexpected aligned snapshot path")
        files = subprocess.check_output(
            ["git", "-C", str(checkout), "ls-files", "-z"], timeout=self.adapter.index_timeout
        ).split(b"\0")
        tracked = {os.fsdecode(f) for f in files if f}
        scope = SourceScope(checkout, (SourceSpec("all", ("*",), SourceRules()),), SourcePolicy())
        # Load parent rules before nested .gitignore files, as in production traversal.
        for rel in sorted(tracked, key=lambda x: x.count("/")):
            if rel.rsplit("/", 1)[-1] != ".gitignore":
                continue
            path = checkout / rel
            base = rel.rpartition("/")[0]
            if not path.is_symlink() and (
                not base or scope.decide_project(base, is_dir=True).included
            ):
                scope.add_ignore(
                    base,
                    path.read_text(encoding="utf-8", errors="replace").splitlines(),
                    origin=rel,
                )
        included = []
        excluded = 0
        for rel in tracked:
            if is_test_source(rel):
                excluded += 1
                continue
            src = checkout / rel
            if rel.split("/")[0] == ".codegraph" or src.is_symlink() or not src.is_file():
                continue
            if scope.decide_project(rel, is_dir=False).included:
                included.append(rel)
        if not root.exists():
            with tempfile.TemporaryDirectory(dir=parent) as staging:
                stage = Path(staging) / "source"
                stage.mkdir()
                for rel in included:
                    dest = stage / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(checkout / rel, dest)
                stage.rename(root)
        else:
            # Reject stale, added or modified sources before trusting a cached index.
            import filecmp

            found = set()
            for directory, dirs, files in os.walk(root):
                if Path(directory) == root and ".codegraph" in dirs:
                    dirs.remove(".codegraph")
                for file in files:
                    path = Path(directory) / file
                    if path.is_symlink():
                        raise ValueError("unexpected symlink in aligned snapshot")
                    found.add(path.relative_to(root).as_posix())
            if found != set(included) or any(
                not filecmp.cmp(root / f, checkout / f, shallow=False) for f in included
            ):
                raise ValueError("aligned snapshot differs from tracked sources")
        return root, dict(
            source_scope_policy=SOURCE_SCOPE_POLICY_PROD,
            source_checkout_root=str(checkout),
            included_file_count=len(included),
            excluded_test_file_count=excluded,
        )

    def _prepare_index(
        self, repo: str, commit: str, root: Path, rebuild: bool, started: float
    ) -> IndexInfo:
        """A ready record is published only after native status confirms the root."""
        metadata_dir = contained_path(self.data_root / ".metadata", self.data_root)
        extra = {}
        if self.source_scope == "aligned":
            root, extra = self._aligned_source(root)
            metadata_dir = contained_path(metadata_dir / "aligned", metadata_dir)
        index_dir = contained_path(root / ".codegraph", root)
        metadata = contained_path(metadata_dir / f"{root.name}.json", metadata_dir)
        identity = {
            "repo": repo,
            "base_commit": commit,
            "tool_version": self.expected_version,
            "root": str(root),
            "index_dir": str(index_dir),
            "init_arguments": ["--yes"],
            **extra,
        }
        # Check the file itself as well as its directory before native writes/reads.
        database_exists = contained_path(index_dir / "codegraph.db", index_dir).is_file()
        previous = None
        if metadata.is_file():
            try:
                previous = json.loads(metadata.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                previous = None
        reusable = (
            database_exists
            and isinstance(previous, dict)
            and previous.get("source_scope", "native") == self.source_scope
            and all(previous.get(key) == value for key, value in identity.items())
            and previous.get("state") == "ready"
        )
        if (
            (database_exists or metadata.exists() or index_dir.exists())
            and not reusable
            and not rebuild
        ):
            raise CodeGraphError(
                "index_mismatch", "index identity missing/stale; set REBUILD_INDEX=True"
            )
        try:
            if not reusable or rebuild:
                metadata_dir.mkdir(parents=True, exist_ok=True)
                metadata.unlink(missing_ok=True)
                if database_exists:
                    self.adapter.reindex(root)
                else:
                    self.adapter.initialize(root)
            status_command = self.adapter.status(root)
            status = json.loads(status_command.stdout.decode("utf-8"))
            self._verify_status(status, root, index_dir)
            if not reusable or rebuild:
                record = {
                    **identity,
                    "source_scope": self.source_scope,
                    "state": "ready",
                    "status": status,
                    "prepared_at": datetime.now(timezone.utc).isoformat(),
                }
                write_json(metadata, record)
        except CodeGraphError as exc:
            if exc.kind == "cancelled":
                raise
            raise CodeGraphError("index_error", str(exc), command=exc.command) from exc
        except (ValueError, TypeError, OSError) as exc:
            raise CodeGraphError("index_error", str(exc)) from exc
        return IndexInfo(
            repo,
            commit,
            root,
            index_dir,
            self.expected_version,
            reusable and not rebuild,
            time.perf_counter() - started,
        )

    def _verify_status(self, status: object, root: Path, index_dir: Path) -> None:
        """Reject incomplete, stale, moved or externally changed native indexes."""
        if not isinstance(status, dict) or status.get("initialized") is not True:
            raise ValueError("native index is not initialized")
        if status.get("version") != self.expected_version:
            raise ValueError("status version does not match expected version")
        if Path(str(status.get("projectPath", ""))).resolve() != root:
            raise ValueError("native status points to a different project")
        if Path(str(status.get("indexPath", ""))).resolve() != index_dir:
            raise ValueError("native status points to a different index")
        if not contained_path(index_dir / "codegraph.db", index_dir).is_file():
            raise ValueError("native database is missing")
        index = status.get("index", {})
        if isinstance(index, dict) and (
            index.get("state", "complete") != "complete" or index.get("reindexRecommended")
        ):
            raise ValueError("native index requires reindexing")
        pending = status.get("pendingChanges", {})
        if isinstance(pending, dict) and any(
            pending.get(key, 0) for key in ("added", "modified", "removed")
        ):
            raise ValueError("native index has pending source changes")
        if status.get("worktreeMismatch"):
            raise ValueError("native index belongs to another worktree")
