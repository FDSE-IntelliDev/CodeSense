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
import unicodedata
from collections import deque
from contextlib import contextmanager
from dataclasses import asdict, replace
from pathlib import Path

from codesense.lang.paths import is_test_source
from codesense.source.models import SourcePolicy, SourceRules, SourceSpec
from codesense.source.scope import SourceScope

from .models import ClaudeError, SnapshotInfo, SnapshotSubmodule
from .submodules import clone_submodule as _clone_submodule
from .submodules import read_submodule_urls, resolve_module_url, transport_options

SOURCE_SCOPE_POLICY_PROD = "codesense-default:2"
SOURCE_SCOPE_POLICY_ALL = "git-tracked-all"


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
    """The root repository and its pinned modules download only during preparation."""
    _clone_submodule(f"https://github.com/{repo}.git", destination, timeout)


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
        self,
        *,
        data_root: Path,
        projects_dir: Path,
        prepare_timeout: float,
        lock_timeout: float,
        include_test_files: bool = False,
    ) -> None:
        if not isinstance(include_test_files, bool):
            raise ValueError("include_test_files must be a boolean")
        self.data_root = data_root.expanduser().resolve()
        self.projects_dir = contained_path(
            projects_dir, self.data_root / "projects", allow_root=True
        )
        self.prepare_timeout = positive_timeout(prepare_timeout)
        self.lock_timeout = positive_timeout(lock_timeout)
        self.include_test_files = include_test_files
        self.source_scope_policy = (
            SOURCE_SCOPE_POLICY_ALL if include_test_files else SOURCE_SCOPE_POLICY_PROD
        )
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
        base_name = f"{repo.replace('/', '__')}__{commit}"
        # Physically isolate production-scoped snapshots from full tracked trees.
        name = base_name if self.include_test_files else f"{base_name}__prod"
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
                submodules = _export_project(clone, source, commit, repo, stage, deadline)
                if self.include_test_files:
                    excluded_counts = {"test": 0, "default_excluded": 0}
                else:
                    submodules, excluded_counts = _prune_production_scope(source, submodules)
                entries = _inventory(source)
                body = {
                    "schema_version": 3,
                    "repo": repo,
                    "base_commit": commit,
                    "include_test_files": self.include_test_files,
                    "source_scope_policy": self.source_scope_policy,
                    "excluded_file_counts": excluded_counts,
                    "files": entries,
                    "submodules": [asdict(module) for module in submodules],
                }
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
                    submodules,
                    self.include_test_files,
                    self.source_scope_policy,
                    excluded_counts,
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
            version = body.get("schema_version")
            allowed_versions = (1, 2, 3) if self.include_test_files else (3,)
            if version not in allowed_versions or (
                body.get("repo"),
                body.get("base_commit"),
            ) != (repo, commit):
                raise ValueError("snapshot manifest identity mismatch")
            if version == 3:
                if (
                    body.get("include_test_files") is not self.include_test_files
                    or body.get("source_scope_policy") != self.source_scope_policy
                ):
                    raise ValueError("snapshot manifest scope policy mismatch")
                excluded_counts = _manifest_excluded_counts(body)
            else:
                excluded_counts = {"test": 0, "default_excluded": 0}
            if _inventory(root, check_readonly=True) != body["files"]:
                raise ValueError("snapshot content differs from manifest")
            submodules = _manifest_submodules(body, root)
        except (ValueError, OSError, KeyError, TypeError, RuntimeError, ClaudeError) as error:
            raise ClaudeError("snapshot_mismatch", str(error)) from error
        return SnapshotInfo(
            repo,
            commit,
            root,
            hashlib.sha256(encoded).hexdigest(),
            True,
            time.monotonic() - started,
            submodules,
            self.include_test_files,
            self.source_scope_policy,
            excluded_counts,
        )


def _manifest_excluded_counts(body: dict) -> dict[str, int]:
    """Validate v3 scope exclusion counts without accepting booleans or negatives."""
    raw = body.get("excluded_file_counts")
    if not isinstance(raw, dict):
        raise ValueError("invalid excluded_file_counts")
    counts: dict[str, int] = {}
    for key in ("test", "default_excluded"):
        value = raw.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"invalid excluded_file_counts[{key!r}]")
        counts[key] = value
    return counts


def _prune_production_scope(
    source: Path, submodules: tuple[SnapshotSubmodule, ...]
) -> tuple[tuple[SnapshotSubmodule, ...], dict[str, int]]:
    """Align exported files with CodeSense's production SourceScope and test classifier."""
    root = source.resolve()
    scope = SourceScope(
        root,
        (SourceSpec("all", ("*",), SourceRules()),),
        SourcePolicy(),
    )
    for module in submodules:
        module_root = (root / module.path).resolve()
        if module_root.is_dir() and module_root.is_relative_to(root):
            scope.register_repository(module_root)

    counts = {"test": 0, "default_excluded": 0}

    def count_tree(directory: Path) -> None:
        for current, _, files in os.walk(directory, followlinks=False):
            current_path = Path(current)
            for name in files:
                rel = (current_path / name).relative_to(root).as_posix()
                counts["test" if is_test_source(rel) else "default_excluded"] += 1

    def walk(relative: str) -> None:
        directory = root / relative if relative else root
        decision = scope.decide_project(relative, is_dir=True) if relative else None
        if decision is not None and not decision.traverse:
            count_tree(directory)
            shutil.rmtree(directory)
            return
        ignore = directory / ".gitignore"
        if (decision is None or decision.included) and ignore.is_file() and not ignore.is_symlink():
            scope.add_ignore(
                relative,
                ignore.read_text(encoding="utf-8", errors="replace").splitlines(),
                origin=ignore.relative_to(root).as_posix(),
            )
        with os.scandir(directory) as entries:
            children = sorted(entries, key=lambda entry: entry.name)
        for entry in children:
            child = f"{relative}/{entry.name}".lstrip("/")
            if entry.is_dir(follow_symlinks=False):
                walk(child)
                continue
            if is_test_source(child):
                Path(entry.path).unlink()
                counts["test"] += 1
            elif not scope.decide_project(child, is_dir=False).included:
                Path(entry.path).unlink()
                counts["default_excluded"] += 1

    walk("")

    # Remove in-root symlinks whose target was pruned, while leaving escaping symlinks
    # untouched so _inventory still rejects them as a security violation.
    while True:
        removed_link = False
        for current, _, files in os.walk(root, followlinks=False):
            current_path = Path(current)
            for name in files:
                link_path = current_path / name
                if not link_path.is_symlink():
                    continue
                raw_target = os.readlink(link_path)
                lexical = Path(os.path.normpath(str(link_path.parent / raw_target)))
                if not lexical.is_relative_to(root):
                    continue
                try:
                    link_path.resolve(strict=True)
                except OSError:
                    link_path.unlink()
                    counts["default_excluded"] += 1
                    removed_link = True
        if not removed_link:
            break

    # Remove directories emptied by pruning so no empty test/vendor shells remain.
    for current, _, _ in os.walk(root, topdown=False, followlinks=False):
        current_path = Path(current)
        if current_path != root and not any(current_path.iterdir()):
            current_path.rmdir()

    kept_submodules = tuple(module for module in submodules if (root / module.path).is_dir())
    return kept_submodules, counts


def _path_key(value: str) -> str:
    """Match canonical Unicode and case aliases before a filesystem can merge them."""
    return unicodedata.normalize("NFC", value).casefold()


def _manifest_submodules(body: dict, root: Path) -> tuple[SnapshotSubmodule, ...]:
    """Old v1 exporters rejected gitlinks; v2+ records and validates their identities."""
    values = body["submodules"] if body["schema_version"] >= 2 else []
    if not isinstance(values, list):
        raise ValueError("invalid submodule manifest")
    modules = []
    seen = set()
    for value in values:
        module = SnapshotSubmodule(**value)
        if not all(
            isinstance(part, str) for part in (module.path, module.url, module.commit)
        ) or not re.fullmatch(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}", module.commit):
            raise ValueError("invalid submodule identity")
        path = Path(module.path)
        if (
            path.is_absolute()
            or path.as_posix() in ("", ".")
            or ".." in path.parts
            or any(_path_key(part) == ".git" for part in path.parts)
            or _path_key(module.path) in seen
        ):
            raise ValueError("invalid submodule path")
        target = root / path
        if target.is_symlink() or not target.is_dir() or not target.resolve().is_relative_to(root):
            raise ValueError("module directory is missing or unsafe")
        resolve_module_url(module.url, module.url)
        seen.add(_path_key(module.path))
        modules.append(module)
    return tuple(modules)


def _export_project(
    clone: Path, source: Path, commit: str, repo: str, stage: Path, deadline: float
) -> tuple[SnapshotSubmodule, ...]:
    """Iteratively export fixed trees, sharing one deadline and one object clone per identity."""
    pending = deque([(clone, source, commit, f"https://github.com/{repo}.git", "")])
    downloaded: dict[tuple[str, str], Path] = {}
    modules = []
    case_paths: dict[str, str] = {}
    while pending:
        parent, output, pin, parent_url, prefix = pending.popleft()
        gitlinks = _export(
            parent, output, pin, stage, deadline, prefix=prefix, case_paths=case_paths
        )
        urls = read_submodule_urls(
            output, tuple(path for path, _ in gitlinks), _remaining(deadline)
        )
        for path, child_pin in gitlinks:
            full_path = f"{prefix}/{path}".lstrip("/")
            url = resolve_module_url(urls[path], parent_url)
            identity = (url, child_pin)
            if identity not in downloaded:
                child = stage / f"submodule-{len(downloaded)}"
                try:
                    _clone_submodule(url, child, _remaining(deadline))
                    try:
                        actual = _git(
                            child, "rev-parse", f"{child_pin}^{{commit}}", deadline=deadline
                        )
                    except subprocess.CalledProcessError:
                        _git(
                            child,
                            *transport_options(),
                            "fetch",
                            "--no-tags",
                            "origin",
                            child_pin,
                            deadline=deadline,
                        )
                        actual = _git(
                            child, "rev-parse", f"{child_pin}^{{commit}}", deadline=deadline
                        )
                    if actual.decode().strip().lower() != child_pin:
                        raise ClaudeError("checkout_error", f"module commit mismatch: {full_path}")
                except subprocess.TimeoutExpired:
                    raise
                except (OSError, subprocess.SubprocessError) as error:
                    raise ClaudeError(
                        "checkout_error",
                        f"cannot prepare submodule {full_path}@{child_pin}: {type(error).__name__}",
                    ) from error
                downloaded[identity] = child
            target = output / path
            target.mkdir(parents=True)
            modules.append(SnapshotSubmodule(full_path, url, child_pin))
            pending.append((downloaded[identity], target, child_pin, url, full_path))
    return tuple(sorted(modules, key=lambda module: module.path))


def _export(
    clone: Path,
    source: Path,
    commit: str,
    stage: Path,
    deadline: float,
    *,
    prefix: str = "",
    case_paths: dict[str, str] | None = None,
) -> tuple[tuple[str, str], ...]:
    """Export tracked blobs in one Git batch; ignore export-ignore and checkout filters."""
    listing = _git(clone, "ls-tree", "-rz", "--full-tree", commit, deadline=deadline)
    entries = []
    gitlinks = []
    if case_paths is None:
        case_paths = {}
    for row in listing.split(b"\0"):
        if not row:
            continue
        header, raw_path = row.split(b"\t", 1)
        mode, kind, oid = header.decode("ascii").split()
        name = raw_path.decode("utf-8")
        path = Path(name)
        if path.is_absolute() or any(
            part == ".." or _path_key(part) == ".git" for part in path.parts
        ):
            raise ClaudeError("snapshot_unsupported_content", "unsafe tracked path")
        full = Path(prefix) / path
        for index in range(1, len(full.parts) + 1):
            component = Path(*full.parts[:index]).as_posix()
            previous = case_paths.setdefault(_path_key(component), component)
            if previous != component:
                raise ClaudeError("snapshot_unsupported_content", "case-colliding tracked paths")
        if kind == "commit" and mode == "160000":
            gitlinks.append((name, oid))
            continue
        if kind != "blob" or mode not in {"100644", "100755", "120000"}:
            raise ClaudeError("snapshot_unsupported_content", "unsupported Git mode")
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
    return tuple(gitlinks)


def _inventory(root: Path, *, check_readonly: bool = False) -> list[dict]:
    """Hash the exact tree once, including link targets and executable modes."""
    entries = []
    for directory, directories, files in os.walk(root, followlinks=False):
        if check_readonly and Path(directory).stat().st_mode & 0o222:
            raise ValueError("snapshot directory is writable")
        for name in sorted(directories + files):
            path = Path(directory) / name
            if _path_key(name) == ".git":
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
