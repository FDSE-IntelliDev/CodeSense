"""Download a revision once and publish a verified, read-only tracked-source snapshot."""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from .models import ClaudeError, SnapshotInfo


def positive_timeout(value: float) -> float:
    """Reject booleans, infinities and nonpositive process budgets."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("timeout must be a finite positive number")
    if not math.isfinite(value) or value <= 0:
        raise ValueError("timeout must be a finite positive number")
    return float(value)


def contained_path(path: Path, parent: Path, *, allow_root: bool = False) -> Path:
    """Resolve symlinks before checking the dedicated baseline boundary."""
    if path.expanduser().is_symlink() or parent.expanduser().is_symlink():
        raise ValueError("managed paths and boundary roots must not be symlinks")
    path, parent = path.expanduser().resolve(), parent.expanduser().resolve()
    if not path.is_relative_to(parent) or (path == parent and not allow_root):
        raise ValueError(f"path must be inside {parent}")
    return path


def _clone(repo: str, destination: Path, timeout: float) -> None:
    """Only this operation accesses GitHub; existing snapshots never fetch."""
    subprocess.run(
        ["git", "clone", "--no-checkout", "--", f"https://github.com/{repo}.git", str(destination)],
        check=True,
        capture_output=True,
        timeout=timeout,
    )


def _remaining(deadline: float) -> float:
    """Share one preparation budget across all Git commands."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ClaudeError("prepare_timeout", "source preparation timed out")
    return remaining


def _git(root: Path, *args: str, deadline: float) -> bytes:
    """Never check out or run target-repository hooks."""
    return subprocess.check_output(
        ["git", "-C", str(root), *args], stderr=subprocess.PIPE, timeout=_remaining(deadline)
    )


def _remove_staging(root: Path) -> None:
    """Undo read-only permissions only within this call's owned temporary tree."""
    for directory, _, files in os.walk(root, followlinks=False):
        Path(directory).chmod(0o700)
        for name in files:
            path = Path(directory) / name
            if not path.is_symlink():
                path.chmod(0o600)
    shutil.rmtree(root)


class ClaudeProjectManager:
    """Own the source identity cache, preparation locks and external ready manifests."""

    def __init__(
        self, *, data_root: Path, projects_dir: Path, prepare_timeout: float, lock_timeout: float
    ) -> None:
        self.data_root = data_root.expanduser().resolve()
        self.projects_dir = contained_path(
            projects_dir, self.data_root / "projects", allow_root=True
        )
        self.prepare_timeout = positive_timeout(prepare_timeout)
        self.lock_timeout = positive_timeout(lock_timeout)
        self._cache: dict[tuple[str, str], SnapshotInfo | ClaudeError] = {}

    def reset_run_cache(self) -> None:
        """A new evaluation must recheck on-disk integrity once per used revision."""
        self._cache.clear()

    def prepare(self, repo: str, base_commit: str) -> SnapshotInfo:
        """Missing means download; existing but invalid means reject without overwriting."""
        if (
            not isinstance(repo, str)
            or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo, re.ASCII)
            or any(part in {".", ".."} for part in repo.split("/"))
        ):
            raise ClaudeError("input_error", "invalid owner/repository")
        if not isinstance(base_commit, str) or not re.fullmatch(
            r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}", base_commit
        ):
            raise ClaudeError("input_error", "base_commit must be a full Git SHA")
        key = (repo, base_commit.lower())
        cached = self._cache.get(key)
        if isinstance(cached, ClaudeError):
            raise cached
        if cached is not None:
            return replace(cached, reused=True, prepare_elapsed=0.0)
        started = time.monotonic()
        try:
            info = self._prepare(*key, started=started)
        except ClaudeError as error:
            self._cache[key] = error
            raise
        except subprocess.TimeoutExpired as error:
            failure = ClaudeError("prepare_timeout", "source preparation timed out")
            self._cache[key] = failure
            raise failure from error
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            failure = ClaudeError(
                "checkout_error", f"cannot prepare source: {type(error).__name__}"
            )
            self._cache[key] = failure
            raise failure from error
        self._cache[key] = info
        return info

    def _prepare(self, repo: str, commit: str, *, started: float) -> SnapshotInfo:
        """Serialize publication of one revision, not the entire source cache."""
        name = f"{repo.replace('/', '__')}__{commit}"
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        root = contained_path(self.projects_dir / name, self.projects_dir)
        metadata = contained_path(self.data_root / ".metadata", self.data_root)
        metadata.mkdir(parents=True, exist_ok=True)
        manifest = contained_path(metadata / f"{name}.json", metadata)
        with self._lock(metadata, name):
            if root.exists() or manifest.exists():
                return self._reuse(root, manifest, repo, commit, started)
            staging_root = contained_path(self.data_root / ".staging", self.data_root)
            staging_root.mkdir(parents=True, exist_ok=True)
            stage = Path(tempfile.mkdtemp(prefix="snapshot-", dir=staging_root))
            try:
                deadline = started + self.prepare_timeout
                clone = stage / "git"
                _clone(repo, clone, _remaining(deadline))
                actual = (
                    _git(clone, "rev-parse", f"{commit}^{{commit}}", deadline=deadline)
                    .decode()
                    .strip()
                )
                if actual.lower() != commit:
                    raise ClaudeError("checkout_error", "Git commit identity mismatch")
                source = stage / "source"
                source.mkdir()
                _export(clone, source, commit, stage, deadline)
                entries = _inventory(source)
                body = {"schema_version": 1, "repo": repo, "base_commit": commit, "files": entries}
                encoded = json.dumps(body, ensure_ascii=True, sort_keys=True).encode()
                ready = stage / "manifest.json"
                ready.write_bytes(encoded)
                # A crash between these renames leaves an explicitly invalid, never trusted cache.
                source.rename(root)
                # On macOS a directory must remain writable until its rename completes.
                _make_readonly(root)
                ready.replace(manifest)
                return SnapshotInfo(
                    repo,
                    commit,
                    root,
                    hashlib.sha256(encoded).hexdigest(),
                    False,
                    time.monotonic() - started,
                )
            finally:
                _remove_staging(stage)

    @contextmanager
    def _lock(self, metadata: Path, name: str):
        """Wait a bounded time for another process preparing the same revision."""
        directory = contained_path(metadata / "locks", metadata)
        directory.mkdir(exist_ok=True)
        lock = contained_path(directory / f"{name}.lock", directory)
        with lock.open("a+b") as stream:
            deadline = time.monotonic() + self.lock_timeout
            while True:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise ClaudeError("lock_timeout", "source snapshot is locked") from None
                    time.sleep(min(0.05, max(0, deadline - time.monotonic())))
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    def _reuse(
        self, root: Path, manifest: Path, repo: str, commit: str, started: float
    ) -> SnapshotInfo:
        """Directory names alone are never sufficient evidence of source identity."""
        try:
            if not root.is_dir() or not manifest.is_file():
                raise ValueError("snapshot or ready manifest is missing")
            encoded = manifest.read_bytes()
            body = json.loads(encoded)
            if not isinstance(body, dict):
                raise ValueError("snapshot manifest must be an object")
            if (body.get("schema_version"), body.get("repo"), body.get("base_commit")) != (
                1,
                repo,
                commit,
            ):
                raise ValueError("snapshot manifest identity mismatch")
            if _inventory(root, check_readonly=True) != body["files"]:
                raise ValueError("snapshot content differs from manifest")
        except (ValueError, OSError, KeyError, TypeError, RuntimeError) as error:
            raise ClaudeError("snapshot_mismatch", str(error)) from error
        return SnapshotInfo(
            repo,
            commit,
            root,
            hashlib.sha256(encoded).hexdigest(),
            True,
            time.monotonic() - started,
        )


def _export(clone: Path, source: Path, commit: str, stage: Path, deadline: float) -> None:
    """Export tracked blobs in one Git batch; ignore export-ignore and checkout filters."""
    listing = _git(clone, "ls-tree", "-rz", "--full-tree", commit, deadline=deadline)
    entries = []
    case_paths: dict[str, str] = {}
    for row in listing.split(b"\0"):
        if not row:
            continue
        header, raw_path = row.split(b"\t", 1)
        mode, kind, oid = header.decode("ascii").split()
        name = raw_path.decode("utf-8")
        path = Path(name)
        if path.is_absolute() or any(part in {"..", ".git"} for part in path.parts):
            raise ClaudeError("snapshot_unsupported_content", "unsafe tracked path")
        if kind != "blob" or mode not in {"100644", "100755", "120000"}:
            raise ClaudeError("snapshot_unsupported_content", "submodule or unsupported Git mode")
        for index in range(1, len(path.parts) + 1):
            prefix = Path(*path.parts[:index]).as_posix()
            previous = case_paths.setdefault(prefix.casefold(), prefix)
            if previous != prefix:
                raise ClaudeError("snapshot_unsupported_content", "case-colliding tracked paths")
        entries.append((name, mode, oid))
    # Spool to disk so large repositories do not require a second full in-memory copy.
    with (stage / "objects").open("w+b") as objects:
        subprocess.run(
            ["git", "-C", str(clone), "cat-file", "--batch"],
            input="".join(f"{oid}\n" for _, _, oid in entries).encode(),
            stdout=objects,
            stderr=subprocess.PIPE,
            check=True,
            timeout=_remaining(deadline),
        )
        objects.seek(0)
        for name, mode, oid in entries:
            header = objects.readline().decode("ascii").split()
            if len(header) != 3 or header[:2] != [oid, "blob"]:
                raise ClaudeError("checkout_error", "invalid Git blob response")
            size = int(header[2])
            target = source / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("wb") as stream:
                remaining = size
                while remaining:
                    chunk = objects.read(min(65536, remaining))
                    if not chunk:
                        raise ClaudeError("checkout_error", "truncated Git blob")
                    stream.write(chunk)
                    remaining -= len(chunk)
            if objects.read(1) != b"\n":
                raise ClaudeError("checkout_error", "invalid Git blob delimiter")
            if mode == "120000":
                link = target.read_text()
                if Path(link).is_absolute():
                    raise ClaudeError("snapshot_unsupported_content", "absolute source symlink")
                target.unlink()
                target.symlink_to(link)
            else:
                with target.open("rb") as stream:
                    if stream.read(128).startswith(b"version https://git-lfs.github.com/spec/v1\n"):
                        raise ClaudeError(
                            "snapshot_unsupported_content", "unmaterialized LFS pointer"
                        )
                target.chmod(0o755 if mode == "100755" else 0o644)


def _inventory(root: Path, *, check_readonly: bool = False) -> list[dict]:
    """Hash the exact tree once, including link targets and executable modes."""
    entries = []
    for directory, directories, files in os.walk(root, followlinks=False):
        if check_readonly and Path(directory).stat().st_mode & 0o222:
            raise ValueError("snapshot directory is writable")
        for name in sorted(directories + files):
            path = Path(directory) / name
            if name == ".git":
                raise ValueError("snapshot must not contain .git")
            if path.is_symlink():
                resolved = path.resolve(strict=True)
                if not resolved.is_relative_to(root):
                    raise ValueError("source symlink escapes snapshot")
                content = os.readlink(path).encode()
                mode = "120000"
                digest = hashlib.sha256(content).hexdigest()
            elif path.is_file():
                status = path.stat()
                if check_readonly and status.st_mode & 0o222:
                    raise ValueError("snapshot file is writable")
                mode = "100755" if status.st_mode & stat.S_IXUSR else "100644"
                hasher = hashlib.sha256()
                with path.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(65536), b""):
                        hasher.update(chunk)
                digest = hasher.hexdigest()
            elif path.is_dir():
                continue
            else:
                raise ValueError("unsupported snapshot file type")
            entries.append(
                {"path": path.relative_to(root).as_posix(), "mode": mode, "sha256": digest}
            )
    return sorted(entries, key=lambda entry: entry["path"])


def _make_readonly(root: Path) -> None:
    """Protect source files as an additional guard; tool policy is enforced separately."""
    for directory, _, files in os.walk(root, followlinks=False):
        for name in files:
            path = Path(directory) / name
            if not path.is_symlink():
                path.chmod(0o555 if path.stat().st_mode & stat.S_IXUSR else 0o444)
        Path(directory).chmod(0o555)
